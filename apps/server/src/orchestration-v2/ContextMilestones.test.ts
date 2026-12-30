import { describe, expect, it } from "@effect/vitest";

import {
  contextBudget,
  contextReminderText,
  contextTier,
  decideContextMilestone,
  modelIsAnswering,
  readingKey,
  type ContextMilestoneState,
} from "./ContextMilestones.ts";

describe("contextBudget", () => {
  it("measures against a token threshold, or a fraction of the window up to 1", () => {
    expect(
      contextBudget("claudeAgent", { maxTokens: 1_000_000, autoCompactThreshold: 400_000 }),
    ).toBe(400_000);
    expect(contextBudget("claudeAgent", { maxTokens: 1_000_000, autoCompactThreshold: 1 })).toBe(
      1_000_000,
    );
    expect(contextBudget("claudeAgent", { autoCompactThreshold: 1 })).toBeNull();
  });

  it("uses 244,800 only for the Codex effective window", () => {
    expect(contextBudget("codex", { maxTokens: 258_400 })).toBe(244_800);
    expect(contextBudget("claudeAgent", { maxTokens: 258_400 })).toBe(258_400);
    expect(contextBudget("codex", { maxTokens: 475_000 })).toBe(475_000);
    expect(contextBudget("codex", { maxTokens: 258_400, autoCompactThreshold: 200_000 })).toBe(
      200_000,
    );
  });

  it("has no budget without a usable size", () => {
    expect(contextBudget("codex", {})).toBeNull();
    expect(contextBudget("codex", { maxTokens: null })).toBeNull();
    expect(contextBudget("codex", { maxTokens: 0 })).toBeNull();
  });
});

describe("contextTier", () => {
  it("is the highest crossed milestone", () => {
    expect(contextTier(499_999, 1_000_000)).toBe(0);
    expect(contextTier(500_000, 1_000_000)).toBe(50);
    expect(contextTier(899_999, 1_000_000)).toBe(85);
    expect(contextTier(2_000_000, 1_000_000)).toBe(95);
  });
});

describe("contextReminderText", () => {
  it("quotes the real percent with grouped token counts and the thread's own id", () => {
    expect(contextReminderText("t1", 87, 870_000, 1_000_000)).toBe(
      '[context-monitor] Context is at 87% of the context budget (870,000 of 1,000,000 tokens). At a natural breakpoint, call t3_thread_compact with action "keep_working" to compact when this turn ends and resume unfinished work, or "after_turn" to compact and stop. Then end the turn with a brief checkpoint. Continue the task normally.',
    );
  });
});

describe("decideContextMilestone", () => {
  const budget = 1_000_000;
  const observe = (
    used: number,
    over: Partial<Parameters<typeof decideContextMilestone>[1]> = {},
  ): Parameters<typeof decideContextMilestone>[1] => ({
    providerKey: "pt1|n1",
    compactionKey: "c1",
    used,
    budget,
    reading: readingKey(used, `stamp-${used}`),
    nowMs: 1_000,
    ...over,
  });
  const reminded = (used: number, over: Partial<ContextMilestoneState> = {}) => {
    const decision = decideContextMilestone(undefined, observe(used));
    if (decision.type !== "remind") throw new Error("expected a reminder");
    return { ...decision.state, tier: decision.tier, ...over };
  };

  it("reminds the highest crossed tier once and not again within it", () => {
    const first = decideContextMilestone(undefined, observe(960_000));
    expect(first).toMatchObject({ type: "remind", tier: 95, percent: 96 });
    expect(decideContextMilestone(reminded(960_000), observe(990_000)).type).toBe("idle");
  });

  it("starts over after a provider session or native session change", () => {
    expect(
      decideContextMilestone(reminded(960_000), observe(960_000, { providerKey: "pt2|n1" })).type,
    ).toBe("remind");
    expect(
      decideContextMilestone(reminded(720_000), observe(720_000, { providerKey: "pt1|n2" })).type,
    ).toBe("remind");
  });

  it("starts over after a sharp drop but not a small dip", () => {
    const state = reminded(960_000);
    expect(decideContextMilestone(state, observe(720_000)).type).toBe("idle");
    expect(decideContextMilestone(state, observe(719_999, { used: 719_999 })).type).toBe("remind");
    expect(decideContextMilestone(state, observe(120_000)).type).toBe("idle");
  });

  it("ignores the one reading that lags a new compaction, whatever the persisted state", () => {
    const state = reminded(960_000);
    const lagging = decideContextMilestone(state, observe(960_000, { compactionKey: "c2" }));
    expect(lagging).toMatchObject({
      type: "idle",
      state: { tier: 0, staleReading: readingKey(960_000, "stamp-960000") },
    });
    const again = decideContextMilestone(lagging.state, observe(960_000, { compactionKey: "c2" }));
    expect(again.type).toBe("idle");
    // Any other reading counts, even one as high as before.
    const fresh = decideContextMilestone(
      lagging.state,
      observe(965_000, { compactionKey: "c2", reading: readingKey(965_000, "later") }),
    );
    expect(fresh).toMatchObject({ type: "remind", tier: 95 });
  });

  it("waits out a refusal backoff, then tries again", () => {
    const state = reminded(960_000, { tier: 0, retryAfter: 31_000, attempts: 1 });
    expect(decideContextMilestone(state, observe(960_000, { nowMs: 30_999 })).type).toBe("idle");
    expect(decideContextMilestone(state, observe(960_000, { nowMs: 31_000 }))).toMatchObject({
      type: "remind",
      state: { attempts: 1 },
    });
  });

  it("refreshes the high-water mark only in steps of 2% of the budget", () => {
    const state = reminded(720_000);
    const near = decideContextMilestone(state, observe(739_000));
    expect(near.state.highWater).toBe(720_000);
    const far = decideContextMilestone(state, observe(741_000));
    expect(far.state.highWater).toBe(741_000);
  });
});

describe("modelIsAnswering", () => {
  const message = (
    ordinal: number,
    over: Partial<Parameters<typeof modelIsAnswering>[0][number]> = {},
  ) => ({
    ordinal,
    streaming: false,
    status: "completed",
    ...over,
  });

  it("is true for a message still streaming or running, or a finished final answer", () => {
    expect(modelIsAnswering([message(2, { streaming: true, status: "running" })])).toBe(true);
    expect(modelIsAnswering([message(2, { status: "pending" })])).toBe(true);
    expect(modelIsAnswering([message(2, { phase: "final_answer" })])).toBe(true);
  });

  it("is false between messages and for commentary or untagged text that has finished", () => {
    expect(modelIsAnswering([])).toBe(false);
    expect(modelIsAnswering([message(1), message(2, { phase: "commentary" })])).toBe(false);
  });

  it("only the latest message counts, so an older stuck one never blocks the run", () => {
    expect(modelIsAnswering([message(1, { streaming: true, status: "running" }), message(2)])).toBe(
      false,
    );
    expect(
      modelIsAnswering([
        message(1, { phase: "final_answer" }),
        message(2, { phase: "commentary" }),
      ]),
    ).toBe(false);
  });
});
