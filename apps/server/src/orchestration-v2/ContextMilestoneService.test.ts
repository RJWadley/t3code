import { describe, expect, it } from "@effect/vitest";
import {
  CommandId,
  EventId,
  MessageId,
  NodeId,
  ProjectId,
  ProviderThreadId,
  ProviderTurnId,
  RunAttemptId,
  RunId,
  ThreadId,
} from "@t3tools/contracts/baseSchemas";
import type {
  OrchestrationV2DomainEvent,
  OrchestrationV2ProviderTurn,
} from "@t3tools/contracts/orchestrationV2";
import { ProviderDriverKind, ProviderInstanceId } from "@t3tools/contracts/providerInstance";
import * as DateTime from "effect/DateTime";
import * as Deferred from "effect/Deferred";
import * as Effect from "effect/Effect";
import * as Layer from "effect/Layer";
import * as Queue from "effect/Queue";
import * as Schema from "effect/Schema";
import * as SqlClient from "effect/sql/SqlClient";
import * as TestClock from "effect/testing/TestClock";
import * as Tracer from "effect/Tracer";

import * as ProviderReplayHarness from "../../testkit/ProviderReplayHarness.ts";
import * as SqlitePersistence from "../persistence/Sqlite.ts";
import * as ServerSettings from "../serverSettings.ts";
import * as ContextMilestoneService from "./ContextMilestoneService.ts";
import * as EventSink from "./EventSink.ts";
import * as Orchestrator from "./Orchestrator.ts";
import * as ProviderAdapterRegistry from "./ProviderAdapterRegistry.ts";

const NOW_MS = Date.parse("2026-12-25T12:00:00.000Z");
const at = (offset = 0) => DateTime.makeUnsafe(NOW_MS + offset);
const threadId = ThreadId.make("budget-thread");
const runId = RunId.make("run-1");
const instanceId = ProviderInstanceId.make("codex");
const providerThreadId = ProviderThreadId.make("provider-thread");
const nodeId = NodeId.make("root-node");
const attemptId = RunAttemptId.make("attempt-1");
const modelSelection = { instanceId, model: "test-model" };
const MAX = 1_000_000;

class NotSteerable extends Schema.TaggedError<NotSteerable>()("NotSteerable", {}) {}

let readings = 0;
function turn(usedTokens: number): OrchestrationV2ProviderTurn {
  readings += 1;
  return {
    id: ProviderTurnId.make("provider-turn-1"),
    providerThreadId,
    nodeId,
    runAttemptId: attemptId,
    nativeTurnRef: null,
    ordinal: 1,
    status: "running",
    startedAt: at(),
    completedAt: null,
    tokenUsage: {
      usedTokens,
      maxTokens: MAX,
      updatedAt: DateTime.formatIso(at(readings)),
    },
  };
}

function withoutUsage({ tokenUsage: _usage, ...rest }: OrchestrationV2ProviderTurn) {
  return rest;
}

/** A thread with one running run whose first turn has not reported usage yet. */
function seedEvents(): Array<OrchestrationV2DomainEvent> {
  const messageId = MessageId.make("message-1");
  const occurredAt = at();
  return [
    {
      id: EventId.make("seed:thread"),
      type: "thread.created",
      threadId,
      occurredAt,
      payload: {
        id: threadId,
        projectId: ProjectId.make("project"),
        title: "Budget thread",
        createdBy: "user",
        creationSource: "web",
        providerInstanceId: instanceId,
        modelSelection,
        runtimeMode: "full-access",
        interactionMode: "default",
        branch: null,
        worktreePath: null,
        activeProviderThreadId: providerThreadId,
        lineage: { rootThreadId: threadId, parentThreadId: null, relationshipToParent: null },
        forkedFrom: null,
        createdAt: at(),
        updatedAt: at(),
        archivedAt: null,
        settledOverride: null,
        settledAt: null,
        lastVisitedAt: at(),
        deletedAt: null,
      },
    },
    {
      id: EventId.make("seed:provider-thread"),
      type: "provider-thread.updated",
      threadId,
      occurredAt,
      payload: {
        id: providerThreadId,
        driver: ProviderDriverKind.make("codex"),
        providerInstanceId: instanceId,
        providerSessionId: null,
        appThreadId: threadId,
        ownerNodeId: nodeId,
        nativeThreadRef: null,
        nativeConversationHeadRef: null,
        status: "active",
        firstRunOrdinal: 1,
        lastRunOrdinal: 1,
        handoffIds: [],
        forkedFrom: null,
        pendingBackgroundTasks: [],
        createdAt: at(),
        updatedAt: at(),
      },
    },
    {
      id: EventId.make("seed:message"),
      type: "message.updated",
      threadId,
      occurredAt,
      payload: {
        id: messageId,
        threadId,
        runId,
        nodeId,
        role: "user",
        text: "Build the feature",
        attachments: [],
        streaming: false,
        createdBy: "user",
        creationSource: "web",
        createdAt: at(),
        updatedAt: at(),
      },
    },
    {
      id: EventId.make("seed:run"),
      type: "run.created",
      threadId,
      runId,
      occurredAt,
      payload: {
        id: runId,
        threadId,
        ordinal: 1,
        providerInstanceId: instanceId,
        modelSelection,
        providerThreadId,
        userMessageId: messageId,
        rootNodeId: nodeId,
        activeAttemptId: attemptId,
        status: "running",
        requestedAt: at(),
        startedAt: at(),
        completedAt: null,
        checkpointId: null,
        contextHandoffId: null,
      },
    },
    {
      id: EventId.make("seed:turn"),
      type: "provider-turn.updated",
      threadId,
      occurredAt,
      payload: withoutUsage(turn(1)),
    },
  ];
}

function usageEvent(usedTokens: number): OrchestrationV2DomainEvent {
  return {
    id: EventId.make(`usage:${usedTokens}:${readings}`),
    type: "provider-turn.updated",
    threadId,
    occurredAt: at(),
    payload: turn(usedTokens),
  };
}

function makeRuntime(onDispatch: (commandId: CommandId) => Effect.Effect<void, NotSteerable>) {
  const databaseLayer = SqlitePersistence.layerMemory;
  const baseRuntime = ProviderReplayHarness.layerWithRegistry(
    { name: "context-milestones" },
    ProviderAdapterRegistry.layerFromAdapters([]),
    {
      databaseLayer,
      runEffectWorker: false,
      settings: { contextMilestoneRemindersEnabled: true },
    },
  );
  const orchestrator = Layer.effect(
    Orchestrator.OrchestratorV2,
    Effect.gen(function* () {
      const real = yield* Orchestrator.OrchestratorV2;
      return Orchestrator.OrchestratorV2.of({
        ...real,
        dispatch: (command) =>
          onDispatch(command.commandId).pipe(
            Effect.as({ sequence: 1, storedEvents: [] }),
            Effect.mapError(
              (error) =>
                new Orchestrator.OrchestratorDispatchError({
                  commandId: command.commandId,
                  commandType: command.type,
                  cause: error.message,
                }),
            ),
          ),
      });
    }),
  ).pipe(Layer.provide(baseRuntime));
  return Layer.mergeAll(
    databaseLayer,
    baseRuntime,
    ServerSettings.layerTest({ contextMilestoneRemindersEnabled: true }),
    orchestrator,
  );
}

describe("ContextMilestoneService", () => {
  it.effect("keeps its dedupe and refusal backoff across a restart", () =>
    Effect.gen(function* () {
      yield* TestClock.setTime(NOW_MS);
      const dispatched: Array<string> = [];
      let refuse = false;
      const handled = yield* Queue.unbounded<void>();
      const tracer = Tracer.make({
        span(options) {
          const span = new Tracer.NativeSpan(options);
          const end = span.end.bind(span);
          span.end = (...args) => {
            end(...args);
            if (span.name === "ContextMilestoneService.handle")
              Queue.offerUnsafe(handled, undefined);
          };
          return span;
        },
      });
      const delivered = yield* Queue.unbounded<string>();
      const runtime = makeRuntime((commandId) =>
        refuse
          ? Effect.fail(new NotSteerable())
          : Effect.sync(() => {
              dispatched.push(commandId);
              Queue.offerUnsafe(delivered, commandId);
            }),
      );
      yield* Effect.gen(function* () {
        const sink = yield* EventSink.EventSinkV2;
        yield* sink.write({ events: seedEvents() });
        const handleEvent = (usedTokens: number) =>
          Effect.gen(function* () {
            // The story below needs the reminder events to arrive in order, one handled at a time.
            yield* sink.write({ events: [usageEvent(usedTokens)] });
            yield* Queue.take(handled);
          });
        const sql = yield* SqlClient.SqlClient;
        const stored = () =>
          sql<{ readonly tier: number; readonly attempts: number }>`
            SELECT tier, attempts FROM context_milestone_state WHERE thread_id = ${threadId}
          `.pipe(Effect.map((rows) => rows[0]));

        // The first process reminds at 70% once.
        yield* Effect.scoped(
          Effect.gen(function* () {
            const service = yield* ContextMilestoneService.make;
            yield* service.start();
            yield* Effect.yieldNow;
            yield* handleEvent(720_000);
            expect(dispatched).toHaveLength(1);
            expect(dispatched[0]).toMatch(/^server:context-milestone:budget-thread:\d+:70:0$/);
            yield* handleEvent(730_000);
            expect(dispatched).toHaveLength(1);
          }),
        );
        expect((yield* stored())?.tier).toBe(70);

        // A new process starts with no memory of its own and must not repeat the reminder.
        yield* Effect.scoped(
          Effect.gen(function* () {
            const service = yield* ContextMilestoneService.make;
            yield* service.start();
            yield* Effect.yieldNow;
            yield* handleEvent(740_000);
            expect(dispatched).toHaveLength(1);
            // A refused reminder is retried after the backoff, as a new command.
            refuse = true;
            yield* handleEvent(870_000);
            expect(dispatched).toHaveLength(1);
            expect(yield* stored()).toEqual({ tier: 70, attempts: 1 });
            refuse = false;
            yield* handleEvent(880_000);
            expect(dispatched).toHaveLength(1);
            yield* TestClock.adjust("31 seconds");
            yield* handleEvent(890_000);
            expect(dispatched).toHaveLength(2);
            expect(dispatched[1]).toMatch(/^server:context-milestone:budget-thread:\d+:85:1$/);
          }),
        );
        expect(yield* stored()).toEqual({ tier: 85, attempts: 0 });
        yield* Deferred.make<void>();
      }).pipe(Effect.provide(runtime), Effect.withTracer(tracer));
    }),
  );
});
