import type { OrchestrationV2ProviderTurnTokenUsage } from "@t3tools/contracts/orchestrationV2";

export const CONTEXT_MILESTONES = [50, 70, 85, 95] as const;
export const CONTEXT_REMINDER_DRIVERS: ReadonlySet<string> = new Set([
  "codex",
  "claudeAgent",
  "antigravity",
]);

// Codex reports a 258400 effective window but compacts late, so percentages use 244800.
const CODEX_EFFECTIVE_WINDOW = 258_400;
const CODEX_BUDGET = 244_800;
/** Used tokens below this share of the high-water mark mean the context was compacted. */
const COMPACTION_DROP = 0.75;
/** The high-water mark is only rewritten after growing by this share of the budget. */
const HIGH_WATER_STEP = 0.02;
const HIGH_WATER_REFRESH_MS = 3_600_000;
export const REMINDER_RETRY_MS = 30_000;
export const STATE_FORGET_MS = 30 * 24 * 3_600_000;

/** What T3 remembers of one thread's reminders; persisted so a restart never repeats one. */
export interface ContextMilestoneState {
  /** The active provider thread and its native session; a new one starts over. */
  readonly providerKey: string;
  /** The latest completed compaction of that provider thread; a new one starts over. */
  readonly compactionKey: string;
  /** The highest milestone already sent in this cycle. */
  readonly tier: number;
  /** Tells a restarted cycle apart in the ids of its reminders. */
  readonly cycle: number;
  readonly highWater: number;
  readonly seenAt: number;
  /** A reading taken before the provider reported usage after a compaction: ignored. */
  readonly staleReading: string | null;
  readonly retryAfter: number;
  /** Refused sends so far, so a retry is not a replay of the refused command. */
  readonly attempts: number;
}

/** The tokens percentages are measured against, or null when the provider gave no usable size. */
export function contextBudget(
  driver: string,
  usage: Pick<OrchestrationV2ProviderTurnTokenUsage, "maxTokens" | "autoCompactThreshold">,
): number | null {
  const maximum =
    usage.maxTokens !== undefined && (usage.maxTokens ?? 0) > 0 ? usage.maxTokens : null;
  const threshold = usage.autoCompactThreshold;
  if (threshold !== undefined && threshold > 0) {
    // Up to 1 is a fraction of the window; anything else is a token count.
    if (threshold <= 1) return maximum === null ? null : threshold * maximum;
    return threshold;
  }
  if (driver === "codex" && maximum === CODEX_EFFECTIVE_WINDOW) return CODEX_BUDGET;
  return maximum;
}

/**
 * Whether a steer would cut off text the model is writing: its latest assistant message is still
 * streaming, or is a finished final answer, so the turn is about to end. A steer interrupts the
 * model's current response and restarts it, so a reminder must wait for work between messages.
 */
export function modelIsAnswering(
  messages: ReadonlyArray<{
    readonly ordinal: number;
    readonly streaming: boolean;
    readonly status: string;
    readonly phase?: string | undefined;
  }>,
): boolean {
  const latest = messages.reduce<(typeof messages)[number] | undefined>(
    (found, message) => (found === undefined || message.ordinal > found.ordinal ? message : found),
    undefined,
  );
  return (
    latest !== undefined &&
    (latest.streaming ||
      latest.status === "pending" ||
      latest.status === "running" ||
      latest.phase === "final_answer")
  );
}

/** The highest crossed milestone, or 0. */
export function contextTier(used: number, budget: number): number {
  return CONTEXT_MILESTONES.findLast((percent) => used >= (budget * percent) / 100) ?? 0;
}

export function contextReminderText(
  _threadId: string,
  percent: number,
  used: number,
  budget: number,
): string {
  const tokens = (value: number) => Math.trunc(value).toLocaleString("en-US");
  return (
    `[context-monitor] Context is at ${percent}% of the context budget (${tokens(used)} of ` +
    `${tokens(budget)} tokens). At a natural breakpoint, call t3_thread_compact with action ` +
    `"keep_working" to compact when this turn ends and resume unfinished work, or "after_turn" ` +
    `to compact and stop. Then end the turn with a brief checkpoint. Continue the task normally.`
  );
}

/** A reading is told apart by its tokens and the time the provider stamped it. */
export const readingKey = (used: number, updatedAt: string) => `${used}|${updatedAt}`;

export interface ContextObservation {
  readonly providerKey: string;
  readonly compactionKey: string;
  readonly used: number;
  readonly budget: number;
  readonly reading: string;
  readonly nowMs: number;
}

export type ContextMilestoneDecision =
  | { readonly type: "idle"; readonly state: ContextMilestoneState }
  | {
      readonly type: "remind";
      readonly state: ContextMilestoneState;
      readonly tier: number;
      readonly percent: number;
    };

/**
 * Starts a new cycle after a provider-session switch, a newer compaction (whose lagging usage
 * reading is ignored until the provider reports another) or a sharp drop in usage, then decides
 * whether a higher milestone than the one already sent has been crossed.
 */
export function decideContextMilestone(
  stored: ContextMilestoneState | undefined,
  observed: ContextObservation,
): ContextMilestoneDecision {
  const { used, budget, nowMs } = observed;
  let state = stored;
  let staleReading: string | null = null;
  if (state !== undefined) {
    if (state.providerKey !== observed.providerKey) state = undefined;
    else if (state.compactionKey !== observed.compactionKey) {
      state = undefined;
      staleReading = observed.reading;
    } else if (used < state.highWater * COMPACTION_DROP) state = undefined;
  }
  let current: ContextMilestoneState = state ?? {
    providerKey: observed.providerKey,
    compactionKey: observed.compactionKey,
    tier: 0,
    cycle: nowMs,
    highWater: staleReading === null ? used : 0,
    seenAt: nowMs,
    staleReading,
    retryAfter: 0,
    attempts: 0,
  };
  if (current.staleReading !== null) {
    if (current.staleReading === observed.reading) return { type: "idle", state: current };
    current = { ...current, staleReading: null };
  }
  if (
    used > current.highWater + budget * HIGH_WATER_STEP ||
    nowMs - current.seenAt > HIGH_WATER_REFRESH_MS
  ) {
    current = { ...current, highWater: Math.max(used, current.highWater), seenAt: nowMs };
  }
  const tier = contextTier(used, budget);
  if (tier === 0 || tier <= current.tier || current.retryAfter > nowMs) {
    return { type: "idle", state: current };
  }
  return { type: "remind", state: current, tier, percent: Math.floor((used * 100) / budget) };
}
