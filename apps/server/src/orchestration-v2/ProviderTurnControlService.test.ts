import { assert, it } from "@effect/vitest";
import {
  ProviderSessionId,
  ProviderThreadId,
  ProviderTurnId,
  RunAttemptId,
  ThreadId,
} from "@t3tools/contracts/baseSchemas";
import { makeAnswerWatch } from "@t3tools/provider-core/server/answerWatch";
import type { ProviderAdapterEvent } from "@t3tools/provider-core/server/ProviderAdapter";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Layer from "effect/Layer";
import * as Queue from "effect/Queue";
import * as Stream from "effect/Stream";

import * as McpAppModelContext from "../mcpApps/McpAppModelContext.ts";
import * as EventSink from "./EventSink.ts";
import * as ProjectionStore from "./ProjectionStore.ts";
import * as ProviderSessionManager from "./ProviderSessionManager.ts";
import * as ProviderTurnControlService from "./ProviderTurnControlService.ts";

const threadId = ThreadId.make("thread:restart");
const providerSessionId = ProviderSessionId.make("provider-session:1");
const providerThreadId = ProviderThreadId.make("provider-thread:1");
const providerTurnId = ProviderTurnId.make("provider-turn:1");
const interruptedAttemptId = RunAttemptId.make("attempt:1");
const providerThread = { id: providerThreadId, appThreadId: threadId, providerSessionId };

const text = (streaming: boolean) =>
  ({
    type: "turn_item.updated",
    driver: "test",
    turnItem: {
      id: "item:1",
      type: "assistant_message",
      threadId,
      providerThreadId,
      messageId: "message:1",
      status: streaming ? "running" : "completed",
      streaming,
      text: "That's awesome!",
    },
  }) as unknown as ProviderAdapterEvent;

// A provider turn the control service restarts, with an adapter session that records interrupts.
const open = Effect.fnUntraced(function* () {
  const watch = makeAnswerWatch();
  // The server's events for the thread, which settle a wait when the turn is done.
  const serverEvents = yield* Queue.unbounded<{ readonly event: { readonly type: string } }>();
  const state = { turnStatus: "running", interrupts: 0 };
  const session = {
    interruptTurn: () =>
      Effect.sync(() => {
        state.interrupts += 1;
        state.turnStatus = "interrupted";
      }),
    untilAnswerEnds: watch.untilIdle,
  };
  const layer = ProviderTurnControlService.layer.pipe(
    Layer.provide(
      Layer.mergeAll(
        Layer.succeed(EventSink.EventSinkV2, {
          latestSequence: () => Effect.succeed(0),
          stream: () => Stream.fromEffect(Queue.take(serverEvents)),
        } as never),
        Layer.succeed(McpAppModelContext.McpAppModelContext, {} as never),
        Layer.succeed(ProjectionStore.ProjectionStoreV2, {
          getProviderControlContext: () =>
            Effect.succeed({
              providerThread,
              providerTurn: {
                id: providerTurnId,
                providerThreadId,
                status: state.turnStatus,
                runAttemptId: interruptedAttemptId,
              },
              attempt: { status: state.turnStatus },
            }),
        } as never),
        Layer.succeed(ProviderSessionManager.ProviderSessionManagerV2, {
          get: () => Effect.succeedSome(session),
        } as never),
      ),
    ),
  );
  const restart = (awaitAnswerEnd?: true) =>
    Effect.gen(function* () {
      const control = yield* ProviderTurnControlService.ProviderTurnControlServiceV2;
      yield* control.interruptAndAwaitTerminal({
        threadId,
        providerSessionId,
        providerThreadId,
        providerTurnId,
        interruptedAttemptId,
        ...(awaitAnswerEnd === undefined ? {} : { awaitAnswerEnd }),
      });
    }).pipe(Effect.provide(layer));
  return { watch, state, restart, serverEvents };
});

it.effect("a steer's restart waits for the answer being written, then interrupts", () =>
  Effect.gen(function* () {
    const { watch, state, restart } = yield* open();
    watch.observe(text(true));
    const restarting = yield* Effect.forkChild(restart(true));
    yield* Effect.yieldNow;
    assert.equal(state.interrupts, 0);
    watch.observe(text(false));
    yield* Fiber.join(restarting);
    assert.equal(state.interrupts, 1);
  }),
);

it.effect("a steer's restart leaves a turn that ended while it waited alone", () =>
  Effect.gen(function* () {
    const { watch, state, restart } = yield* open();
    watch.observe(text(true));
    const restarting = yield* Effect.forkChild(restart(true));
    yield* Effect.yieldNow;
    state.turnStatus = "completed";
    watch.observe({ type: "turn.terminal", providerThreadId } as unknown as ProviderAdapterEvent);
    yield* Fiber.join(restarting);
    assert.equal(state.interrupts, 0);
  }),
);

it.effect("an explicit restart interrupts at once, and a steer's when nothing is written", () =>
  Effect.gen(function* () {
    const writing = yield* open();
    writing.watch.observe(text(true));
    yield* writing.restart();
    assert.equal(writing.state.interrupts, 1);

    const idle = yield* open();
    yield* idle.restart(true);
    assert.equal(idle.state.interrupts, 1);
  }),
);

it.effect("a steer's restart stops waiting when the turn settles though no terminal arrives", () =>
  Effect.gen(function* () {
    const { watch, state, restart, serverEvents } = yield* open();
    watch.observe(text(true));
    const restarting = yield* Effect.forkChild(restart(true));
    yield* Effect.yieldNow;
    yield* Effect.yieldNow;
    yield* Effect.yieldNow;
    // Stop on an adapter that never confirms: the server still ends the turn.
    state.turnStatus = "interrupted";
    yield* Queue.offer(serverEvents, { event: { type: "provider-turn.updated" } });
    yield* Fiber.join(restarting);
    assert.equal(state.interrupts, 0);
  }),
);
