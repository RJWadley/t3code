import { assert, it } from "@effect/vitest";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";

import type { ProviderAdapterEvent } from "./ProviderAdapter.ts";
import { makeAnswerWatch } from "./answerWatch.ts";

const thread = { id: "provider-thread:1", appThreadId: "thread:1" };

const answer = (
  state: {
    readonly streaming: boolean;
    readonly phase?: "commentary" | "partial_answer" | "final_answer";
  },
  id = "item:1",
) =>
  ({
    type: "turn_item.updated",
    driver: "test",
    turnItem: {
      id,
      type: "assistant_message",
      threadId: thread.appThreadId,
      providerThreadId: thread.id,
      messageId: `message:${id}`,
      status: state.streaming ? "running" : "completed",
      streaming: state.streaming,
      text: "text",
      ...(state.phase === undefined ? {} : { phase: state.phase }),
    },
  }) as unknown as ProviderAdapterEvent;

const terminal = {
  type: "turn.terminal",
  driver: "test",
  providerThreadId: thread.id,
  status: "completed",
} as unknown as ProviderAdapterEvent;

it("treats text streaming without a phase as a possible answer, until it finishes", () => {
  const watch = makeAnswerWatch();
  assert.isFalse(watch.writing(thread));
  watch.observe(answer({ streaming: true }));
  assert.isTrue(watch.writing(thread));
  watch.observe(answer({ streaming: false }));
  assert.isFalse(watch.writing(thread));
});

it("counts a partial or final answer, but not narration", () => {
  const watch = makeAnswerWatch();
  watch.observe(answer({ streaming: true, phase: "commentary" }));
  assert.isFalse(watch.writing(thread));
  for (const phase of ["partial_answer", "final_answer"] as const) {
    watch.observe(answer({ streaming: true, phase }, `item:${phase}`));
    assert.isTrue(watch.writing(thread));
    watch.observe(answer({ streaming: false, phase }, `item:${phase}`));
    assert.isFalse(watch.writing(thread));
  }
});

it("reads a message that arrives without an item, but defers to the item when there is one", () => {
  const watch = makeAnswerWatch();
  const message = (streaming: boolean) =>
    ({
      type: "message.updated",
      driver: "test",
      message: { id: "message:item:1", role: "assistant", threadId: thread.appThreadId, streaming },
    }) as unknown as ProviderAdapterEvent;
  watch.observe(message(true));
  assert.isTrue(watch.writing(thread));
  watch.observe(message(false));
  assert.isFalse(watch.writing(thread));
  // Narration's message is streaming too, but its item says it is not the answer.
  watch.observe(message(true));
  watch.observe(answer({ streaming: true, phase: "commentary" }));
  assert.isFalse(watch.writing(thread));
  watch.observe(message(true));
  assert.isFalse(watch.writing(thread));
});

it("forgets text a turn ended on, and keeps threads apart", () => {
  const watch = makeAnswerWatch();
  watch.observe(answer({ streaming: true }));
  assert.isFalse(watch.writing({ id: "provider-thread:2", appThreadId: "thread:2" }));
  watch.observe(terminal);
  assert.isFalse(watch.writing(thread));
});

it.effect("resumes a waiter when the text finishes or the turn ends", () =>
  Effect.gen(function* () {
    const watch = makeAnswerWatch();
    assert.isUndefined(yield* watch.untilIdle(thread));
    for (const end of [answer({ streaming: false }), terminal]) {
      watch.observe(answer({ streaming: true }));
      const waiter = yield* Effect.forkChild(watch.untilIdle(thread));
      yield* Effect.yieldNow;
      assert.isUndefined(waiter.pollUnsafe());
      watch.observe(end);
      yield* Fiber.join(waiter);
    }
  }),
);
