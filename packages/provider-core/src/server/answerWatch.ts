import * as Effect from "effect/Effect";

import type { ProviderAdapterEvent } from "./ProviderAdapter.ts";

interface WatchedThread {
  readonly id: string;
  readonly appThreadId: string | null;
}

/**
 * Whether a model is writing text that may be its final answer, read from the raw adapter events
 * before any streaming buffer withholds them. Adapters that cannot tell narration from the answer
 * (no `phase`) count as writing it while the text streams; only `commentary` is safe to steer into.
 */
export interface AnswerWatch {
  readonly observe: (event: ProviderAdapterEvent) => void;
  readonly writing: (providerThread: WatchedThread) => boolean;
  /** Forgets everything, as when the session's event stream ended: no terminal will arrive. */
  readonly reset: () => void;
  /** Resolves once the thread is not writing: its text finished or its turn ended. */
  readonly untilIdle: (providerThread: WatchedThread) => Effect.Effect<void>;
}

export function makeAnswerWatch(): AnswerWatch {
  // Writing item ids per thread key. Items carry the provider thread and the app thread, so both
  // key the same set; a message with no item is keyed by its app thread alone.
  const writingByKey = new Map<string, Set<string>>();
  const appThreadByProviderThread = new Map<string, string>();
  const messagesWithItems = new Set<string>();
  const waiters = new Set<() => boolean>();

  const settle = () => {
    for (const waiter of waiters) if (waiter()) waiters.delete(waiter);
  };
  const mark = (keys: ReadonlyArray<string>, itemId: string, writing: boolean) => {
    for (const key of keys) {
      const items = writingByKey.get(key) ?? new Set<string>();
      if (writing) items.add(itemId);
      else items.delete(itemId);
      if (items.size === 0) writingByKey.delete(key);
      else writingByKey.set(key, items);
    }
    if (!writing) settle();
  };
  const endTurn = (providerThreadId: string) => {
    const appThreadId = appThreadByProviderThread.get(providerThreadId);
    writingByKey.delete(providerThreadId);
    if (appThreadId !== undefined) writingByKey.delete(appThreadId);
    settle();
  };

  const writing = (providerThread: WatchedThread) =>
    writingByKey.has(providerThread.id) ||
    (providerThread.appThreadId !== null && writingByKey.has(providerThread.appThreadId));

  return {
    observe: (event) => {
      if (event.type === "turn_item.updated" && event.turnItem.type === "assistant_message") {
        const item = event.turnItem;
        const keys = [
          item.threadId,
          ...(item.providerThreadId === null ? [] : [item.providerThreadId]),
        ];
        if (item.providerThreadId !== null) {
          appThreadByProviderThread.set(item.providerThreadId, item.threadId);
        }
        messagesWithItems.add(item.messageId);
        mark(keys, `message:${item.messageId}`, false);
        mark(
          keys,
          item.id,
          item.phase !== "commentary" &&
            (item.streaming || item.status === "running" || item.status === "pending"),
        );
        return;
      }
      if (event.type === "message.updated" && event.message.role === "assistant") {
        // An adapter that sends items judges the text there; this covers one that sends only messages.
        if (messagesWithItems.has(event.message.id)) return;
        mark([event.message.threadId], `message:${event.message.id}`, event.message.streaming);
        return;
      }
      if (event.type === "turn.terminal") endTurn(event.providerThreadId);
    },
    writing,
    reset: () => {
      writingByKey.clear();
      settle();
    },
    untilIdle: (providerThread) =>
      Effect.suspend(() =>
        !writing(providerThread)
          ? Effect.void
          : Effect.callback<void>((resume) => {
              const waiter = () => {
                if (writing(providerThread)) return false;
                resume(Effect.void);
                return true;
              };
              waiters.add(waiter);
              return Effect.sync(() => {
                waiters.delete(waiter);
              });
            }),
      ),
  };
}
