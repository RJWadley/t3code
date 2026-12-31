import type { EnvironmentId } from "@t3tools/contracts/baseSchemas";
import {
  planPersonalAppUpdate,
  type PersonalAppUpdateSource,
  type UpdatableMachine,
} from "@t3tools/client-runtime/update-servers";

import type { PersonalApkInstallResult } from "./personal-apk";

/** A server that does not answer for this long counts as unreachable, as a sleeping Mac does. */
export const LINK_TIMEOUT_MS = 20_000;
/** How long servers that did not answer get to come back, once another server said no. */
export const RECONNECT_WAIT_MS = 30_000;
const RECONNECT_POLL_MS = 3_000;

export interface PersonalAppProblem {
  readonly label: string;
  readonly reason:
    | "refused"
    | "no-permission"
    | "expired"
    | "mismatch"
    | "download"
    | "unreachable";
  /** What the server refused with, for `refused`. */
  readonly refusal?: unknown;
}

/**
 * "offline" is not an error: no personal-feed server was connected, or none answered, so the app
 * was not checked. Like an unreachable server in "Update all", it waits for the next run.
 */
export interface PersonalAppOutcome {
  readonly status: PersonalApkInstallResult | "offline";
  readonly problems?: ReadonlyArray<PersonalAppProblem>;
}

export interface PersonalAppUpdateDeps {
  /** Read when the step starts, so servers restarted earlier in the run are seen as they are now. */
  readonly machines: () => ReadonlyArray<UpdatableMachine>;
  readonly appVersion: string | null;
  /** A fresh signed link from that server's current connection, or null without one. */
  readonly mintLink: (environmentId: EnvironmentId, signal: AbortSignal) => Promise<string | null>;
  /** Whether a failed mint was the server saying no, rather than the connection failing. */
  readonly isRefusal: (error: unknown) => boolean;
  readonly install: (url: string) => Promise<PersonalApkInstallResult>;
  readonly linkTimeoutMs?: number;
  /** How long to keep asking servers that did not answer, once another server said no. */
  readonly reconnectWaitMs?: number;
}

type Link =
  | { readonly _tag: "url"; readonly url: string }
  | { readonly _tag: "unreachable" }
  | { readonly _tag: "refused"; readonly error: unknown };

async function mintLink(
  deps: PersonalAppUpdateDeps,
  environmentId: EnvironmentId,
  timeoutMs: number,
): Promise<Link> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const timedOut = new Promise<null>((resolve) =>
    controller.signal.addEventListener("abort", () => resolve(null)),
  );
  try {
    const url = await Promise.race([deps.mintLink(environmentId, controller.signal), timedOut]);
    return url === null ? { _tag: "unreachable" } : { _tag: "url", url };
  } catch (error) {
    return !controller.signal.aborted && deps.isRefusal(error)
      ? { _tag: "refused", error }
      : { _tag: "unreachable" };
  } finally {
    clearTimeout(timer);
  }
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

type Attempt =
  | { readonly _tag: "done"; readonly status: "prompted" | "permission" }
  | { readonly _tag: "current" }
  | { readonly _tag: "silent" }
  | { readonly _tag: "failed"; readonly problem: PersonalAppProblem };

/**
 * One server: a fresh link, then the native download with its package, signer and version checks.
 * An expired link is replaced once. Links are bounded by `deadline`; an install that has started
 * is never cut short.
 */
async function attempt(
  deps: PersonalAppUpdateDeps,
  { environmentId, label }: PersonalAppUpdateSource,
  deadline: number,
): Promise<Attempt> {
  const linkTimeout = deps.linkTimeoutMs ?? LINK_TIMEOUT_MS;
  for (let tries = 0; ; tries++) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      return tries === 0
        ? { _tag: "silent" }
        : { _tag: "failed", problem: { label, reason: "expired" } };
    }
    const link = await mintLink(deps, environmentId, Math.min(linkTimeout, remaining));
    if (link._tag === "unreachable") return { _tag: "silent" };
    if (link._tag === "refused") {
      return { _tag: "failed", problem: { label, reason: "refused", refusal: link.error } };
    }
    const result = await deps.install(link.url);
    if (result === "prompted" || result === "permission") return { _tag: "done", status: result };
    if (result === "current") return { _tag: "current" };
    if (result === "missing" && tries === 0) continue;
    const reason =
      result === "missing" ? "expired" : result === "mismatch" ? "mismatch" : "download";
    return { _tag: "failed", problem: { label, reason } };
  }
}

/**
 * The app step of "Update everything": each connected feed server in turn (a refusal moves on: the
 * server listing the newest app may not hold the file). Silent servers get a bounded wait, started
 * after the first pass, once another server has failed: one restarted by this run may be the only
 * source. A server reporting the app current never hides a known newer app that failed.
 */
export async function updatePersonalApp(deps: PersonalAppUpdateDeps): Promise<PersonalAppOutcome> {
  if (deps.appVersion === null) return { status: "unavailable" };
  const firstMachines = deps.machines();
  const first = planPersonalAppUpdate(firstMachines, deps.appVersion);
  if (first._tag === "offline") return { status: "offline" };
  if (first._tag === "current") return { status: "current" };
  if (first._tag === "no-permission") {
    return {
      status: "unavailable",
      problems: first.labels.map((label) => ({ label, reason: "no-permission" as const })),
    };
  }

  const problems: PersonalAppProblem[] = [];
  /** Servers whose answer is final, so asking again would not change it. */
  const settled = new Set<EnvironmentId>();
  /** Servers not yet settled that may still serve the app: silent, or not connected right now. */
  const pending = new Map<EnvironmentId, string>();
  /** Servers whose own feed lists a newer app than this one. */
  const listedNewer = new Set<EnvironmentId>();
  let currentSeen = false;
  let lastMachines = firstMachines;

  const note = (sources: ReadonlyArray<PersonalAppUpdateSource>) => {
    for (const { environmentId, label, version } of sources) {
      if (settled.has(environmentId)) continue;
      pending.set(environmentId, label);
      if (version !== null) listedNewer.add(environmentId);
    }
  };
  /** Whether a newer app that this run knows of has not been fetched or has failed. */
  const newerOutstanding = () =>
    problems.length > 0 || [...listedNewer].some((id) => !settled.has(id));

  const pass = async (
    sources: ReadonlyArray<PersonalAppUpdateSource>,
    deadline: number,
  ): Promise<PersonalAppOutcome | null> => {
    for (const source of sources) {
      if (settled.has(source.environmentId)) continue;
      const result = await attempt(deps, source, deadline);
      if (result._tag === "done") return { status: result.status };
      if (result._tag === "silent") continue;
      settled.add(source.environmentId);
      pending.delete(source.environmentId);
      if (result._tag === "failed") {
        problems.push(result.problem);
      } else {
        // The file it serves is not newer than this app, whatever its feed lists. That says nothing
        // about another server's newer app, so only end the run if none is outstanding.
        currentSeen = true;
        if (!newerOutstanding()) return { status: "current" };
      }
    }
    return null;
  };

  note(first.sources);
  note(first.reconnecting);
  const done = await pass(first.sources, Infinity);
  if (done !== null) return done;

  // Another server said no and some did not answer: wait for them to reconnect, then ask again
  // from fresh connection state. Only the links are bounded; an install is never interrupted.
  if (problems.length > 0 && pending.size > 0) {
    const deadline = Date.now() + (deps.reconnectWaitMs ?? RECONNECT_WAIT_MS);
    while (pending.size > 0 && newerOutstanding() && Date.now() < deadline) {
      await sleep(Math.min(RECONNECT_POLL_MS, Math.max(deadline - Date.now(), 0)));
      lastMachines = deps.machines();
      // Earlier looks found a newer app and a server that could not be asked: that evidence is
      // kept, so a fresh look at different servers cannot turn it into "up to date".
      const plan = planPersonalAppUpdate(lastMachines, deps.appVersion, new Set(pending.keys()));
      const sources = plan._tag === "available" ? plan.sources : [];
      if (plan._tag === "available") note(plan.reconnecting);
      note(sources);
      for (const id of pending.keys()) {
        const machine = lastMachines.find(({ environmentId }) => environmentId === id);
        if (machine === undefined || machine.turnedOff === true) {
          pending.delete(id);
          listedNewer.delete(id);
        }
      }
      const retried = await pass(sources, deadline);
      if (retried !== null) return retried;
    }
  }

  if (problems.length === 0) {
    // Nothing failed. Servers that never answered leave the app not checked, unless none of them
    // lists a newer app and another said it is current.
    const unansweredNewer = [...pending.keys()].some((id) => listedNewer.has(id));
    return currentSeen && !unansweredNewer ? { status: "current" } : { status: "offline" };
  }
  for (const [id, label] of pending) {
    // Back and answering, but this connection may not fetch from it: say so rather than "silent".
    const machine = lastMachines.find(({ environmentId }) => environmentId === id);
    const forbidden = machine?.connected === true && !machine.canMaintain;
    problems.push({ label, reason: forbidden ? "no-permission" : "unreachable" });
  }
  const status = problems.some(({ reason }) => reason === "mismatch")
    ? "mismatch"
    : problems.some(({ reason }) => reason === "expired")
      ? "missing"
      : "unavailable";
  return { status, problems };
}
