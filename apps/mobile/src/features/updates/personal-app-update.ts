import type { EnvironmentId } from "@t3tools/contracts/baseSchemas";
import {
  planPersonalAppUpdate,
  type UpdatableMachine,
} from "@t3tools/client-runtime/update-servers";

import type { PersonalApkInstallResult } from "./personal-apk";

/** A server that does not answer for this long counts as unreachable, as a sleeping Mac does. */
export const LINK_TIMEOUT_MS = 20_000;

export interface PersonalAppProblem {
  readonly label: string;
  readonly reason: "refused" | "no-permission" | "expired" | "mismatch" | "download";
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
}

type Link =
  | { readonly _tag: "url"; readonly url: string }
  | { readonly _tag: "unreachable" }
  | { readonly _tag: "refused"; readonly error: unknown };

async function mintLink(deps: PersonalAppUpdateDeps, environmentId: EnvironmentId): Promise<Link> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), deps.linkTimeoutMs ?? LINK_TIMEOUT_MS);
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

/**
 * The app step of "Update everything": a fresh link from each connected personal-feed server in
 * turn, then the native download with its package, signer and version checks. Each link is minted
 * when it is used, after any server restart, and an expired one is replaced once. Only a server
 * that answers can say the app is current, and one that does not is skipped, never waited for.
 */
export async function updatePersonalApp(deps: PersonalAppUpdateDeps): Promise<PersonalAppOutcome> {
  if (deps.appVersion === null) return { status: "unavailable" };
  const plan = planPersonalAppUpdate(deps.machines(), deps.appVersion);
  if (plan._tag === "offline") return { status: "offline" };
  if (plan._tag === "current") return { status: "current" };
  if (plan._tag === "no-permission") {
    return {
      status: "unavailable",
      problems: plan.labels.map((label) => ({ label, reason: "no-permission" as const })),
    };
  }

  const problems: PersonalAppProblem[] = [];
  let unreachable = 0;
  for (const { environmentId, label } of plan.sources) {
    let reachable = false;
    for (let attempt = 0; attempt < 2; attempt++) {
      const link = await mintLink(deps, environmentId);
      if (link._tag === "unreachable") break;
      reachable = true;
      if (link._tag === "refused") {
        problems.push({ label, reason: "refused", refusal: link.error });
        break;
      }
      const result = await deps.install(link.url);
      if (result === "prompted" || result === "current" || result === "permission") {
        return { status: result };
      }
      if (result === "missing" && attempt === 0) continue;
      problems.push({
        label,
        reason: result === "missing" ? "expired" : result === "mismatch" ? "mismatch" : "download",
      });
      break;
    }
    if (!reachable) unreachable += 1;
  }
  if (problems.length === 0 && unreachable === plan.sources.length) return { status: "offline" };
  const status = problems.some(({ reason }) => reason === "mismatch")
    ? "mismatch"
    : problems.some(({ reason }) => reason === "expired")
      ? "missing"
      : "unavailable";
  return { status, problems };
}
