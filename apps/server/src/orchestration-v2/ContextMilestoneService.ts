import { CommandId, MessageId, type ThreadId } from "@t3tools/contracts/baseSchemas";
import type { OrchestrationV2DomainEvent } from "@t3tools/contracts/orchestrationV2";
import * as Clock from "effect/Clock";
import * as Effect from "effect/Effect";
import * as Schema from "effect/Schema";
import * as SqlClient from "effect/sql/SqlClient";
import * as Stream from "effect/Stream";

import { forkParked } from "../serverActivation.ts";
import * as ServerSettings from "../serverSettings.ts";
import {
  CONTEXT_MILESTONES,
  CONTEXT_REMINDER_DRIVERS,
  contextBudget,
  contextReminderText,
  decideContextMilestone,
  modelIsAnswering,
  readingKey,
  REMINDER_RETRY_MS,
  STATE_FORGET_MS,
  type ContextMilestoneState,
} from "./ContextMilestones.ts";
import * as Orchestrator from "./Orchestrator.ts";
import * as ProjectionStore from "./ProjectionStore.ts";

const StateRow = Schema.Struct({
  providerKey: Schema.String,
  compactionKey: Schema.String,
  tier: Schema.Number,
  cycle: Schema.Number,
  highWater: Schema.Number,
  seenAt: Schema.Number,
  staleReading: Schema.NullOr(Schema.String),
  retryAfter: Schema.Number,
  attempts: Schema.Number,
});

const decodeStateRow = Schema.decodeUnknownEffect(StateRow);

const sameState = (left: ContextMilestoneState | undefined, right: ContextMilestoneState) =>
  left !== undefined &&
  Object.entries(right).every(([key, value]) => left[key as keyof typeof left] === value);

const isSlashCommandText = (text: string) => text.trimStart().startsWith("/");

/**
 * Reminds a running agent at 50, 70, 85 and 95% of its context budget, once per milestone and the
 * highest crossed only, by steering a notice into the live turn it is about. A reminder that
 * cannot join that turn is dropped, never queued. What was sent is stored, so restarts, compactions
 * and new provider sessions are told apart from a milestone already reminded.
 */
export const make = Effect.gen(function* () {
  const orchestrator = yield* Orchestrator.OrchestratorV2;
  const projections = yield* ProjectionStore.ProjectionStoreV2;
  const settings = yield* ServerSettings.ServerSettingsService;
  const sql = yield* SqlClient.SqlClient;

  // Threads with a stored row. Others below the first milestone have nothing to reset.
  const known = new Set<ThreadId>();

  const load = Effect.fn("ContextMilestoneService.load")(function* (threadId: ThreadId) {
    const rows = yield* sql<Record<string, unknown>>`
      SELECT provider_key AS "providerKey", compaction_key AS "compactionKey", tier, cycle,
        high_water AS "highWater", seen_at AS "seenAt", stale_reading AS "staleReading",
        retry_after AS "retryAfter", attempts
      FROM context_milestone_state WHERE thread_id = ${threadId}
    `;
    const [row] = rows;
    return row === undefined ? undefined : yield* decodeStateRow(row);
  });

  const save = Effect.fn("ContextMilestoneService.save")(function* (
    threadId: ThreadId,
    state: ContextMilestoneState,
  ) {
    yield* sql`
      INSERT INTO context_milestone_state (
        thread_id, provider_key, compaction_key, tier, cycle, high_water, seen_at, stale_reading,
        retry_after, attempts
      ) VALUES (
        ${threadId}, ${state.providerKey}, ${state.compactionKey}, ${state.tier}, ${state.cycle},
        ${state.highWater}, ${state.seenAt}, ${state.staleReading}, ${state.retryAfter},
        ${state.attempts}
      )
      ON CONFLICT (thread_id) DO UPDATE SET
        provider_key = excluded.provider_key, compaction_key = excluded.compaction_key,
        tier = excluded.tier, cycle = excluded.cycle, high_water = excluded.high_water,
        seen_at = excluded.seen_at, stale_reading = excluded.stale_reading,
        retry_after = excluded.retry_after, attempts = excluded.attempts
    `;
    known.add(threadId);
  });

  const forget = Effect.fn("ContextMilestoneService.forget")(function* (threadId: ThreadId) {
    known.delete(threadId);
    yield* sql`DELETE FROM context_milestone_state WHERE thread_id = ${threadId}`;
  });

  const handle = Effect.fn("ContextMilestoneService.handle")(function* (
    event: OrchestrationV2DomainEvent,
  ) {
    if (event.type !== "provider-turn.updated") return;
    const eventUsage = event.payload.tokenUsage;
    if (event.payload.status !== "running" || eventUsage === undefined) return;
    if (!(yield* settings.getSettings).contextMilestoneRemindersEnabled) return;
    // The smallest budget any driver would use: below its first milestone only a reset matters.
    const floor = contextBudget("codex", eventUsage);
    if (
      floor === null ||
      (eventUsage.usedTokens < (floor * CONTEXT_MILESTONES[0]) / 100 && !known.has(event.threadId))
    )
      return;

    const { threadId } = event;
    const thread = yield* projections.getThread(threadId);
    const activeProviderThreadId = thread.activeProviderThreadId;
    if (thread.archivedAt !== null || thread.deletedAt !== null || activeProviderThreadId === null)
      return;
    const records = yield* projections.getThreadRecords(
      threadId,
      ["runs", "providerThreads", "providerTurns", "runtimeRequests"],
      {
        runStatuses: ["running"],
        providerThreadIds: [activeProviderThreadId],
        providerTurnThreadIds: [activeProviderThreadId],
        runningProviderTurnsOnly: true,
        runtimeRequestStatuses: ["pending"],
      },
    );
    // Only a running run of the thread's active provider thread, with a running turn of its
    // active attempt that reports usage. Nothing else is reminded, and no other reading is used.
    const run = records.runs
      .filter(
        (candidate) =>
          candidate.status === "running" && candidate.providerThreadId === activeProviderThreadId,
      )
      .toSorted((left, right) => right.ordinal - left.ordinal)[0];
    const providerThread = records.providerThreads.find(
      (candidate) => candidate.id === activeProviderThreadId,
    );
    if (
      run === undefined ||
      providerThread === undefined ||
      !CONTEXT_REMINDER_DRIVERS.has(providerThread.driver)
    )
      return;
    const turn = records.providerTurns
      .filter(
        (candidate) =>
          candidate.runAttemptId === run.activeAttemptId &&
          candidate.providerThreadId === activeProviderThreadId &&
          candidate.status === "running" &&
          candidate.tokenUsage !== undefined,
      )
      .toSorted((left, right) => right.ordinal - left.ordinal)[0];
    const usage = turn?.tokenUsage;
    // A question or approval waits for the user; a reminder would only pile on.
    if (
      usage === undefined ||
      records.runtimeRequests.some((request) => request.status === "pending")
    )
      return;
    const budget = contextBudget(providerThread.driver, usage);
    if (budget === null) return;

    const [message, compactions] = yield* Effect.all([
      projections.getThreadRecords(threadId, ["messages"], { messageIds: [run.userMessageId] }),
      projections.getThreadRecords(threadId, ["turnItems"], {
        turnItemTypes: ["compaction"],
        turnItemStatuses: ["completed"],
      }),
    ]);
    // A command turn such as /compact is maintenance, not work to remind.
    if (isSlashCommandText(message.messages[0]?.text ?? "")) return;
    const compaction = compactions.turnItems
      .filter((item) => item.providerThreadId === activeProviderThreadId)
      .toSorted((left, right) => left.ordinal - right.ordinal)
      .at(-1);

    const nowMs = yield* Clock.currentTimeMillis;
    const stored = yield* load(threadId);
    const decision = decideContextMilestone(stored, {
      providerKey: `${activeProviderThreadId}|${providerThread.nativeThreadRef?.nativeId ?? ""}`,
      compactionKey: compaction?.id ?? "",
      used: usage.usedTokens,
      budget,
      reading: readingKey(usage.usedTokens, usage.updatedAt),
      nowMs,
    });
    if (!sameState(stored, decision.state)) {
      yield* save(threadId, decision.state);
    }
    if (decision.type !== "remind") return;

    // Not a refusal: wait for the message to end and try again on the next usage reading. The
    // check under the thread lock decides the race that remains after this read.
    const writing = yield* projections.getThreadRecords(threadId, ["turnItems"], {
      turnItemRunIds: [run.id],
      turnItemTypes: ["assistant_message"],
    });
    if (
      modelIsAnswering(
        writing.turnItems.flatMap((item) => (item.type === "assistant_message" ? [item] : [])),
      )
    )
      return;

    const { state, tier, percent } = decision;
    // Replays of one id are one reminder, so a crash between send and save never repeats it.
    const key = `${threadId}:${state.cycle}:${tier}:${state.attempts}`;
    const sent = yield* orchestrator
      .dispatch({
        type: "message.dispatch",
        commandId: CommandId.make(`server:context-milestone:${key}`),
        threadId,
        messageId: MessageId.make(`message:context-milestone:${key}`),
        text: contextReminderText(threadId, percent, usage.usedTokens, budget, tier),
        notification: {
          source: {
            kind: "system",
            contextMilestone: {
              tier,
              percent,
              usedTokens: usage.usedTokens,
              budgetTokens: Math.floor(budget),
            },
          },
          sourceRunId: run.id,
          outcome: "updated",
          summary: `Context at ${percent}% of budget`,
        },
        attachments: [],
        dispatchMode: { type: "queue_after_active" },
        createdBy: "agent",
        creationSource: "server",
      })
      .pipe(
        Effect.as(true),
        Effect.catch((cause) =>
          Effect.logInfo("context reminder refused", { threadId, tier, cause }).pipe(
            Effect.as(false),
          ),
        ),
      );
    yield* save(
      threadId,
      sent
        ? {
            ...state,
            tier,
            highWater: Math.max(usage.usedTokens, state.highWater),
            seenAt: nowMs,
            retryAfter: 0,
            attempts: 0,
          }
        : { ...state, retryAfter: nowMs + REMINDER_RETRY_MS, attempts: state.attempts + 1 },
    );
  });

  const start = Effect.fn("ContextMilestoneService.start")(function* () {
    const nowMs = yield* Clock.currentTimeMillis;
    yield* sql`DELETE FROM context_milestone_state WHERE seen_at < ${nowMs - STATE_FORGET_MS}`;
    for (const row of yield* sql<{ readonly threadId: ThreadId }>`
      SELECT thread_id AS "threadId" FROM context_milestone_state
    `) {
      known.add(row.threadId);
    }
    yield* forkParked(
      Stream.runForEach(orchestrator.streamReactorEvents("lifecycle"), (event) =>
        handle(event).pipe(
          // A deleted thread has nothing left to remind.
          Effect.catchTags({
            ProjectionStoreThreadNotFoundError: () => forget(event.threadId).pipe(Effect.ignore),
          }),
          Effect.catchCause((cause) =>
            Effect.logWarning("context milestone reminder failed", {
              threadId: event.threadId,
              cause,
            }),
          ),
        ),
      ).pipe(
        Effect.catchCause((cause) =>
          Effect.logWarning("context milestone event stream failed", { cause }),
        ),
      ),
    );
  });
  return { start, handle };
});
