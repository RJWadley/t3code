import type { ProviderThreadId } from "@t3tools/contracts/baseSchemas";
import {
  isListedThreadLineage,
  type OrchestrationV2PendingBackgroundTask,
  type OrchestrationV2ThreadProjection,
} from "@t3tools/contracts/orchestrationV2";
import {
  COMPACTION_SUGGESTION_MIN_TOKENS,
  resumeCompactionAvailableAtMs,
} from "@t3tools/shared/claudeCompaction";
import { derivePendingBackgroundWork } from "@t3tools/shared/orchestrationV2PendingBackgroundWork";
import { runRanAfter } from "@t3tools/shared/orchestrationV2ThreadError";
import * as DateTime from "effect/DateTime";

import { isActiveRun } from "./CommandPolicy.ts";
import { runOutcome } from "./RestartBackgroundNote.ts";

// Claude Code's idleCompaction defaults to 200K and won't go below 100K. Below
// that a cold re-read is cheap, so compacting mostly loses context for little
// saving.
const MIN_CONTEXT_TOKENS = COMPACTION_SUGGESTION_MIN_TOKENS;
// Start this long before the cache expires: enough for the session to resume
// and send the compaction while the cache is still warm.
const LEAD_MS = 2 * 60_000;
const CLAUDE_SESSION_CRON_TASK_PREFIX = "claude-session-cron:";

// ScheduleWakeup and session crons live only in the Claude process without
// blocking process replacement. An owed subagent wake is a background_task too; owed command
// and monitor wakes keep their kind, so IdleCompactionService asks the live session.
function blocksIdleCompaction(
  task: Pick<OrchestrationV2PendingBackgroundTask, "taskId" | "kind">,
): boolean {
  return (
    task.kind === "background_task" ||
    (task.kind === "command" && task.taskId.startsWith(CLAUDE_SESSION_CRON_TASK_PREFIX))
  );
}

// Antigravity follows the BB Idle Compact plugin: at least 100K tokens and 20% of the window.
// Antigravity reports no cache lifetime, so expiry uses the plugin's 30-minute starting estimate
// (it learns longer or shorter lifetimes from observed cache hits; this does not).
const ANTIGRAVITY_MIN_CONTEXT_TOKENS = 100_000;
const ANTIGRAVITY_MIN_CONTEXT_PERCENT = 20;
const ANTIGRAVITY_CACHE_TTL_MS = 30 * 60_000;
const ANTIGRAVITY_MARGIN_MS = 5 * 60_000;
// A short lifetime still leaves a start time: the margin never exceeds this share of it.
const ANTIGRAVITY_MAX_MARGIN_SHARE = 0.2;

/**
 * The window in which an Antigravity thread whose cache was last used at `lastUsageMs` compacts
 * while the cache is still warm, or null when it has expired or the margin leaves no time.
 */
export function antigravityWarmWindow(
  lastUsageMs: number,
  ttlMs: number,
  nowMs: number,
): { readonly startMs: number; readonly endMs: number } | null {
  const margin = Math.min(ANTIGRAVITY_MARGIN_MS, ttlMs * ANTIGRAVITY_MAX_MARGIN_SHARE);
  const endMs = lastUsageMs + ttlMs;
  if (ttlMs - margin <= 0 || nowMs >= endMs) return null;
  return { startMs: endMs - margin, endMs };
}

function latestProviderTurn(
  providerTurns: OrchestrationV2ThreadProjection["providerTurns"],
  providerThreadId: ProviderThreadId,
) {
  return providerTurns
    .filter((turn) => turn.providerThreadId === providerThreadId)
    .reduce<(typeof providerTurns)[number] | undefined>(
      (latest, turn) => (latest === undefined || turn.ordinal > latest.ordinal ? turn : latest),
      undefined,
    );
}

/**
 * Antigravity keeps the context size on its provider thread, not on a turn. The size stays at the
 * last reported value when a turn reports none (and a compaction clears it), so it only counts
 * when the latest turn reported usage of its own: a stale or inflated size never starts a
 * second compaction.
 */
function antigravityIdleWindow(
  providerThread: OrchestrationV2ThreadProjection["providerThreads"][number],
  providerTurns: OrchestrationV2ThreadProjection["providerTurns"],
  latestRun: OrchestrationV2ThreadProjection["runs"][number],
  nowMs: number,
): { readonly startMs: number; readonly endMs: number } | null {
  const usage = providerThread.contextUsage;
  const turn = latestProviderTurn(providerTurns, providerThread.id);
  if (
    usage == null ||
    turn?.status !== "completed" ||
    turn.turnTokenUsage === undefined ||
    turn.turnTokenUsage.usageStatus === "unavailable" ||
    turn.turnTokenUsage.localCommand === true
  )
    return null;
  // Without a known window the share cannot be judged, so the thread is left alone.
  const usedPercent =
    usage.maxTokens === undefined ? 0 : (usage.usedTokens / usage.maxTokens) * 100;
  if (
    usage.usedTokens < ANTIGRAVITY_MIN_CONTEXT_TOKENS ||
    usedPercent < ANTIGRAVITY_MIN_CONTEXT_PERCENT
  )
    return null;
  // The cache was last used by the newer of the turn's end and the run's end.
  const lastUsageMs = Math.max(
    DateTime.toEpochMillis(latestRun.completedAt!),
    turn.completedAt === null ? 0 : DateTime.toEpochMillis(turn.completedAt),
  );
  return antigravityWarmWindow(lastUsageMs, ANTIGRAVITY_CACHE_TTL_MS, nowMs);
}

function latestTokenUsage(
  providerTurns: OrchestrationV2ThreadProjection["providerTurns"],
  providerThreadId: ProviderThreadId | null,
) {
  return providerTurns
    .filter((turn) => turn.providerThreadId === providerThreadId && turn.tokenUsage !== undefined)
    .map((turn) => turn.tokenUsage!)
    .toSorted((left, right) => Date.parse(right.updatedAt) - Date.parse(left.updatedAt))[0];
}

/**
 * A request served fully from cache creates no cache entry and reports no TTL, but it still
 * refreshes the cache. That expiry is unknown, so it is null.
 */
function promptCacheEndMs(usage: ReturnType<typeof latestTokenUsage>): number | null {
  const endMs = Date.parse(usage?.promptCacheExpiresAt ?? "");
  return Number.isFinite(endMs) ? endMs : null;
}

export function isPromptCacheWarm(
  providerTurns: OrchestrationV2ThreadProjection["providerTurns"],
  providerThreadId: ProviderThreadId | null,
  nowMs: number,
): boolean {
  const endMs = promptCacheEndMs(latestTokenUsage(providerTurns, providerThreadId));
  return endMs !== null && nowMs < endMs;
}

export type IdleCompactionRecords = Pick<
  OrchestrationV2ThreadProjection,
  | "thread"
  | "runs"
  | "messages"
  | "providerThreads"
  | "providerTurns"
  | "runtimeRequests"
  | "turnItems"
  | "contextTransfers"
>;

/**
 * When an idle Claude thread should compact, or null when it should not. The
 * window ends when the prompt cache of Claude's last request expires (1h on
 * subscriptions, 5m on API keys); compacting after that pays a full uncached
 * read.
 */
export function idleCompactionWindow(
  {
    thread,
    runs,
    messages,
    providerThreads,
    providerTurns,
    runtimeRequests,
    turnItems,
    contextTransfers,
  }: IdleCompactionRecords,
  nowMs: number,
): {
  readonly runId: (typeof runs)[number]["id"];
  readonly startMs: number;
  readonly endMs: number;
  readonly hasNativeBackgroundWork: boolean;
} | null {
  if (thread.deletedAt !== null || thread.archivedAt !== null) return null;
  if (thread.settledAt !== null || thread.settledOverride === "settled") return null;
  if (thread.snoozedUntil != null && DateTime.toEpochMillis(thread.snoozedUntil) > nowMs)
    return null;
  if (!isListedThreadLineage(thread.lineage)) return null;
  // A removed or steered queued message leaves a cancelled run that never started.
  const latestRun = runs
    .filter((run) => run.status !== "cancelled" || run.startedAt !== null)
    .reduce<(typeof runs)[number] | null>(
      (latest, run) => (latest === null || run.ordinal > latest.ordinal ? run : latest),
      null,
    );
  // A completed run that lost awaited background work waits for its restart-continuation note.
  if (latestRun === null || runOutcome(latestRun) !== "completed" || latestRun.completedAt === null)
    return null;
  const message = messages.find((candidate) => candidate.id === latestRun.userMessageId);
  // Never compact a compaction, so one idle spell compacts at most once.
  if (message === undefined || message.text.trim().toLowerCase() === "/compact") return null;
  // Delegated children report later as their own message, so they never count as native work.
  const pendingNativeBackgroundWork = derivePendingBackgroundWork({
    latestRun,
    runs,
    providerThreads,
    turnItems: turnItems.filter((item) => item.type !== "subagent" || item.origin !== "app_owned"),
    activeProviderThreadId: thread.activeProviderThreadId,
  });
  const providerThread = providerThreads.find(
    (candidate) => candidate.id === thread.activeProviderThreadId,
  );
  const antigravity = providerThread?.driver === "antigravity";
  if (
    runtimeRequests.some((request) => request.status === "pending") ||
    // A pending merge-back belongs to the user's next message.
    contextTransfers.some(
      (transfer) =>
        transfer.type === "merge_back" &&
        transfer.targetThreadId === thread.id &&
        transfer.status === "pending",
    ) ||
    // Antigravity's background commands end with its process, and it has no wake to wait for.
    (antigravity
      ? pendingNativeBackgroundWork.length > 0
      : pendingNativeBackgroundWork.some(blocksIdleCompaction))
  )
    return null;
  // The thread's current selection receives the /compact, so it must still be this session.
  if (
    (providerThread?.driver !== "claudeAgent" && !antigravity) ||
    providerThread.id !== latestRun.providerThreadId ||
    providerThread.providerInstanceId !== thread.providerInstanceId ||
    latestRun.providerInstanceId !== thread.providerInstanceId ||
    // The prompt cache is per model, so compacting on a newly selected model reads cold.
    latestRun.modelSelection.model !== thread.modelSelection.model
  )
    return null;
  if (antigravity) {
    const warm = antigravityIdleWindow(providerThread, providerTurns, latestRun, nowMs);
    return warm === null ? null : { runId: latestRun.id, ...warm, hasNativeBackgroundWork: false };
  }
  const usage = latestTokenUsage(providerTurns, providerThread.id);
  if ((usage?.usedTokens ?? 0) < MIN_CONTEXT_TOKENS) return null;
  const endMs = promptCacheEndMs(usage);
  if (endMs === null || nowMs >= endMs) return null;
  return {
    runId: latestRun.id,
    startMs: endMs - LEAD_MS,
    endMs,
    hasNativeBackgroundWork: pendingNativeBackgroundWork.length > 0,
  };
}

/**
 * Whether a client's "When you return" compaction came from a copy of the thread that is behind:
 * the thread is busy, or the run that ended last left a conversation that is small or still
 * cached, so an up-to-date client would have sent the message as is. Reads only that run, which a
 * dispatch always loads; a run without usage, such as a failed compaction, proves nothing.
 */
export function isStaleReturnCompaction(
  {
    thread,
    runs,
    attempts,
    providerTurns,
  }: Pick<OrchestrationV2ThreadProjection, "thread" | "runs" | "attempts" | "providerTurns">,
  nowMs: number,
): boolean {
  if (runs.some((run) => run.status === "queued" || isActiveRun(run))) return true;
  const latestRun = runs
    .filter((run) => run.startedAt !== null)
    .reduce<(typeof runs)[number] | null>(
      (latest, run) => (latest === null || runRanAfter(run, latest) ? run : latest),
      null,
    );
  // A rewound run's usage describes context the conversation dropped.
  if (latestRun === null || latestRun.status === "rolled_back") return false;
  const attemptIds = new Set(
    attempts.filter((attempt) => attempt.runId === latestRun.id).map((attempt) => attempt.id),
  );
  const usage = providerTurns
    .filter(
      (turn) =>
        turn.providerThreadId === thread.activeProviderThreadId &&
        turn.runAttemptId !== null &&
        attemptIds.has(turn.runAttemptId),
    )
    .flatMap((turn) => (turn.tokenUsage === undefined ? [] : [turn.tokenUsage]))
    .reduce<(typeof providerTurns)[number]["tokenUsage"]>(
      (latest, candidate) =>
        latest === undefined || Date.parse(candidate.updatedAt) >= Date.parse(latest.updatedAt)
          ? candidate
          : latest,
      undefined,
    );
  if (usage === undefined) return false;
  if (usage.usedTokens < MIN_CONTEXT_TOKENS) return true;
  const availableAt = resumeCompactionAvailableAtMs({ provider: "claudeAgent", ...usage });
  return availableAt !== null && nowMs < availableAt;
}
