import {
  CommandId,
  MessageId,
  type ProviderThreadId,
  type RunId,
  type ThreadId,
  type TurnItemId,
} from "@t3tools/contracts/baseSchemas";
import type { OrchestrationV2Run } from "@t3tools/contracts/orchestrationV2";
import * as Duration from "effect/Duration";
import * as Effect from "effect/Effect";
import * as FiberMap from "effect/FiberMap";
import * as Option from "effect/Option";
import * as Stream from "effect/Stream";

import * as Orchestrator from "./Orchestrator.ts";
import { cancelledBeforeStart } from "./RestartBackgroundNote.ts";

/** Providers whose native `/compact` an agent can request. Others refuse the request up front. */
const COMPACTION_DRIVERS: ReadonlySet<string> = new Set(["codex", "claudeAgent", "antigravity"]);
const WAIT_MS = 24 * 60 * 60 * 1_000;
/** Runs read after the requesting one; any newer run is enough to know the thread moved on. */
const NEWER_RUN_WINDOW = 8;

export type AgentCompactionAction = "after_turn" | "keep_working";

const RESUME_TEXT =
  "[context-compaction] Your context was compacted at your request. Resume the unfinished task from the compaction summary. Follow any newer user instructions first. Do not repeat completed work, and do not request another compaction just because of this message.";

export type AgentCompactionRefusal =
  | "not-running"
  | "unsupported-provider"
  | "resumed-by-compaction";

export type AgentCompactionRequestResult =
  | {
      readonly type: "scheduled";
      readonly action: AgentCompactionAction;
      /** The same request was already waiting, so nothing changed. */
      readonly duplicate: boolean;
      /** A different request was waiting and this one took its place. */
      readonly replaced: boolean;
    }
  | { readonly type: "refused"; readonly reason: AgentCompactionRefusal };

/** What a request was made against; any change by the time the turn ends cancels it. */
interface Basis {
  readonly runId: RunId;
  readonly ordinal: number;
  readonly providerThreadId: ProviderThreadId;
  /** The provider thread and its native session; a different one is a different context. */
  readonly sessionKey: string;
  readonly compactions: ReadonlySet<TurnItemId>;
}

const isTerminal = (status: OrchestrationV2Run["status"]) =>
  status === "completed" ||
  status === "failed" ||
  status === "cancelled" ||
  status === "interrupted" ||
  status === "rolled_back";

/**
 * Compacts an agent's own thread only after its turn ends, so a final is never interrupted.
 * A request is dropped, never retried, once the thread differs from what it was made against.
 * Requests live in memory: a server restart forgets them.
 */
export const make = Effect.gen(function* () {
  const orchestrator = yield* Orchestrator.OrchestratorV2;
  const waiting = yield* FiberMap.make<ThreadId>();
  const requests = new Map<
    ThreadId,
    { readonly action: AgentCompactionAction; readonly runId: RunId }
  >();

  const readBasis = Effect.fn("AgentCompaction.readBasis")(function* (
    threadId: ThreadId,
    runId: RunId,
  ) {
    const records = yield* orchestrator.getThreadRecords(
      threadId,
      ["runs", "providerThreads", "turnItems", "messages"],
      { runIds: [runId], turnItemTypes: ["compaction"], turnItemStatuses: ["completed"] },
    );
    const run = records.runs[0];
    const providerThread = records.providerThreads.find(
      (candidate) => candidate.id === records.thread.activeProviderThreadId,
    );
    if (run === undefined || providerThread === undefined) return undefined;
    const message = yield* orchestrator.getThreadRecords(threadId, ["messages"], {
      messageIds: [run.userMessageId],
    });
    return {
      driver: providerThread.driver as string,
      resumed:
        message.messages[0]?.notification?.source.kind === "system" &&
        message.messages[0].notification.source.compactionResume === true,
      basis: {
        runId,
        ordinal: run.ordinal,
        providerThreadId: providerThread.id,
        sessionKey: `${providerThread.id}|${providerThread.nativeThreadRef?.nativeId ?? ""}`,
        compactions: new Set(
          records.turnItems
            .filter((item) => item.providerThreadId === providerThread.id)
            .map((item) => item.id),
        ),
      } satisfies Basis,
    };
  });

  /** Why the request no longer holds, or undefined when the thread is as it was asked about. */
  const staleReason = Effect.fn("AgentCompaction.staleReason")(function* (
    threadId: ThreadId,
    basis: Basis,
    ownCompactionRunId?: RunId,
  ) {
    const records = yield* orchestrator.getThreadRecords(
      threadId,
      ["runs", "providerThreads", "runtimeRequests", "turnItems"],
      {
        latestRunLimit: NEWER_RUN_WINDOW,
        runtimeRequestStatuses: ["pending"],
        turnItemTypes: ["compaction"],
        turnItemStatuses: ["completed"],
      },
    );
    const { thread } = records;
    if (thread.deletedAt !== null || thread.archivedAt !== null) return "the thread was closed";
    const providerThread = records.providerThreads.find(
      (candidate) => candidate.id === thread.activeProviderThreadId,
    );
    // Our own compaction may hand the thread a new native session, so afterwards only the thread counts.
    if (
      providerThread === undefined ||
      (ownCompactionRunId === undefined
        ? `${providerThread.id}|${providerThread.nativeThreadRef?.nativeId ?? ""}` !==
          basis.sessionKey
        : providerThread.id !== basis.providerThreadId)
    )
      return "the provider session changed";
    if (records.runtimeRequests.some((request) => request.status === "pending"))
      return "a question or approval is open";
    if (
      records.turnItems.some(
        (item) =>
          item.providerThreadId === basis.providerThreadId &&
          !basis.compactions.has(item.id) &&
          (ownCompactionRunId === undefined || item.runId !== ownCompactionRunId),
      )
    )
      return "the context was already compacted";
    if (
      records.runs.some(
        (run) =>
          run.ordinal > basis.ordinal &&
          run.id !== ownCompactionRunId &&
          !cancelledBeforeStart(run),
      )
    )
      return "newer work started or is queued";
    return undefined;
  });

  /** Waits for the run to reach a terminal status; none after a day, or when it never existed. */
  const awaitEnd = Effect.fn("AgentCompaction.awaitEnd")(function* (
    threadId: ThreadId,
    runId: RunId,
    afterSequence: number,
  ) {
    const read = orchestrator.getThreadRecords(threadId, ["runs"], { runIds: [runId] }).pipe(
      Effect.map((records) => records.runs[0]),
      Effect.map((run) =>
        run !== undefined && isTerminal(run.status) ? Option.some(run) : Option.none(),
      ),
    );
    const ended = yield* Stream.fromEffect(read).pipe(
      Stream.concat(
        orchestrator
          .streamStoredEventsFrom({ threadId, afterSequence, eventType: "run.updated" })
          .pipe(Stream.mapEffect(() => read)),
      ),
      Stream.filter(Option.isSome),
      Stream.runHead,
      Effect.timeoutOption(Duration.millis(WAIT_MS)),
    );
    return Option.flatten(Option.flatten(ended));
  });

  const drop = (threadId: ThreadId, runId: RunId, reason: string) =>
    Effect.logInfo("agent compaction dropped", { threadId, runId, reason });

  const compactAfterRun = Effect.fn("AgentCompaction.compactAfterRun")(function* (input: {
    readonly threadId: ThreadId;
    readonly basis: Basis;
    readonly action: AgentCompactionAction;
    readonly afterSequence: number;
  }) {
    const { threadId, basis, action } = input;
    const run = yield* awaitEnd(threadId, basis.runId, input.afterSequence);
    if (Option.isNone(run)) return yield* drop(threadId, basis.runId, "the turn never ended");
    // Only a turn that ended on its own is a finished one; a failure or Stop is not a breakpoint.
    if (run.value.status !== "completed")
      return yield* drop(threadId, basis.runId, `the turn ${run.value.status}`);
    const stale = yield* staleReason(threadId, basis);
    if (stale !== undefined) return yield* drop(threadId, basis.runId, stale);

    const key = `${threadId}:${basis.runId}`;
    const compactMessageId = MessageId.make(`message:agent-compact:${key}`);
    const sequence = yield* orchestrator.getThreadEventSequence(threadId);
    // Replays of one id are one compaction, so duplicate or crashed-and-retried requests never
    // compact twice.
    yield* orchestrator.dispatch({
      type: "message.dispatch",
      commandId: CommandId.make(`server:agent-compact:${key}`),
      threadId,
      messageId: compactMessageId,
      text: "/compact",
      attachments: [],
      createdBy: "agent",
      creationSource: "mcp",
      dispatchMode: { type: "start_immediately" },
    });
    const { runs } = yield* orchestrator.getThreadRecords(threadId, ["runs"], {
      latestRunLimit: NEWER_RUN_WINDOW,
    });
    const compaction = runs.find((run) => run.userMessageId === compactMessageId);
    if (compaction === undefined) return yield* drop(threadId, basis.runId, "no compaction run");
    // Work that arrived since the check keeps its place ahead of the compaction, which is then moot.
    if (
      runs.some(
        (run) =>
          run.ordinal > basis.ordinal &&
          run.ordinal < compaction.ordinal &&
          !cancelledBeforeStart(run),
      )
    ) {
      if (compaction.status === "queued") {
        yield* orchestrator.dispatch({
          type: "queued-run.cancel",
          commandId: CommandId.make(`server:agent-compact-cancel:${key}`),
          threadId,
          runId: compaction.id,
        });
      }
      return yield* drop(threadId, basis.runId, "newer work started first");
    }
    if (action === "after_turn") return;

    const finished = yield* awaitEnd(threadId, compaction.id, sequence);
    if (Option.isNone(finished) || finished.value.status !== "completed")
      return yield* drop(threadId, basis.runId, "the compaction did not complete");
    // Some providers complete the turn even when the compaction failed.
    const { turnItems } = yield* orchestrator.getThreadRecords(threadId, ["turnItems"], {
      turnItemTypes: ["compaction"],
      turnItemRunIds: [compaction.id],
    });
    if (turnItems.some((item) => item.status !== "completed"))
      return yield* drop(threadId, basis.runId, "the compaction failed");
    const afterCompaction = yield* staleReason(threadId, basis, compaction.id);
    if (afterCompaction !== undefined) return yield* drop(threadId, basis.runId, afterCompaction);

    yield* orchestrator.dispatch({
      type: "message.dispatch",
      commandId: CommandId.make(`server:agent-compact-resume:${key}`),
      threadId,
      messageId: MessageId.make(`message:agent-compact-resume:${key}`),
      text: RESUME_TEXT,
      attachments: [],
      notification: {
        source: { kind: "system", compactionResume: true },
        sourceRunId: basis.runId,
        outcome: "updated",
        summary: "Resumed after compaction",
      },
      createdBy: "agent",
      creationSource: "server",
      dispatchMode: { type: "queue_after_active" },
    });
  });

  const request = Effect.fn("AgentCompaction.request")(function* (input: {
    readonly threadId: ThreadId;
    readonly action: AgentCompactionAction;
  }): Effect.fn.Return<AgentCompactionRequestResult, Orchestrator.OrchestratorV2Error> {
    const { threadId, action } = input;
    const shell = yield* orchestrator.getThreadShell(threadId);
    if (shell === null || shell.activeRunId === null)
      return { type: "refused", reason: "not-running" };
    const read = yield* readBasis(threadId, shell.activeRunId);
    if (read === undefined || !COMPACTION_DRIVERS.has(read.driver))
      return { type: "refused", reason: "unsupported-provider" };
    // A turn that a compaction restarted must do its work first, or two requests could chase each other.
    if (read.resumed && action === "keep_working")
      return { type: "refused", reason: "resumed-by-compaction" };
    const current = requests.get(threadId);
    if (current?.action === action && current.runId === read.basis.runId)
      return { type: "scheduled", action, duplicate: true, replaced: false };
    const afterSequence = yield* orchestrator.getThreadEventSequence(threadId);
    requests.set(threadId, { action, runId: read.basis.runId });
    // Starting a request for the thread interrupts the one it replaces.
    yield* compactAfterRun({ threadId, basis: read.basis, action, afterSequence }).pipe(
      Effect.catchCause((cause) =>
        Effect.logWarning("agent compaction failed", { threadId, cause }),
      ),
      Effect.ensuring(
        Effect.sync(() => {
          const stored = requests.get(threadId);
          if (stored?.runId === read.basis.runId && stored.action === action)
            requests.delete(threadId);
        }),
      ),
      FiberMap.run(waiting, threadId, { startImmediately: true }),
    );
    return { type: "scheduled", action, duplicate: false, replaced: current !== undefined };
  });

  /** Withdraws the thread's waiting request; true when there was one. */
  const cancel = Effect.fn("AgentCompaction.cancel")(function* (threadId: ThreadId) {
    const had = requests.delete(threadId);
    yield* FiberMap.remove(waiting, threadId);
    return had;
  });

  return { request, cancel };
});

export type AgentCompaction = Effect.Success<typeof make>;
