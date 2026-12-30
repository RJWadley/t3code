import type { UpdateServersResult } from "@t3tools/client-runtime/update-servers";

import type { PersonalAppOutcome } from "./personal-app-update";

export interface UpdateEverythingProblem {
  readonly title: string;
  readonly reason: string;
}

/** What the providers step did: a line for what it updated, and what it could not. */
export interface ProvidersStageResult {
  readonly summary: string | null;
  readonly failure: UpdateEverythingProblem | null;
}

export type UpdateEverythingStage = "servers" | "providers" | "app";

/** How the app step ended. `skipped` means earlier problems were left for the user to see first. */
export type AppStageResult =
  | PersonalAppOutcome
  | { readonly status: "skipped" }
  | { readonly status: "failed"; readonly reason: string };

export interface UpdateEverythingRun {
  readonly servers: UpdateServersResult;
  readonly providers: ProvidersStageResult;
  readonly app: AppStageResult;
}

export interface UpdateEverythingSteps {
  readonly onStage: (stage: UpdateEverythingStage) => void;
  /** The stock "Update all" for servers, including its confirmation. Resolves null when declined. */
  readonly servers: () => Promise<UpdateServersResult | null>;
  /** Called once servers were updated, so the restarted ones can answer the next step. */
  readonly afterServers: () => Promise<void>;
  /** The stock "Update all" for providers. Reports its own failures, so it never rejects. */
  readonly providers: () => Promise<ProvidersStageResult>;
  /** Asked once, when servers or providers left problems, because the app update replaces the screen. */
  readonly confirmAppDespiteProblems: () => Promise<boolean>;
  readonly app: () => Promise<PersonalAppOutcome>;
  readonly errorText: (error: unknown) => string;
}

/**
 * Servers first, then providers, and this app last: installing it replaces the running app, so
 * nothing after it would be seen. Resolves null when the server confirmation was declined.
 */
export async function updateEverything(
  steps: UpdateEverythingSteps,
): Promise<UpdateEverythingRun | null> {
  steps.onStage("servers");
  const servers = await steps.servers();
  if (servers === null) return null;
  if (servers.updated > 0) await steps.afterServers();

  steps.onStage("providers");
  const providers = await steps.providers();

  const leftProblems = servers.issues.length > 0 || providers.failure !== null;
  if (leftProblems && !(await steps.confirmAppDespiteProblems())) {
    return { servers, providers, app: { status: "skipped" } };
  }

  steps.onStage("app");
  try {
    return { servers, providers, app: await steps.app() };
  } catch (error) {
    return { servers, providers, app: { status: "failed", reason: steps.errorText(error) } };
  }
}

/**
 * The app step needs another try, as opposed to done, current, left for the user to decide, or not
 * checked because no update server answered (`offline`, which waits for the next run).
 */
export const appStageNeedsAttention = (app: AppStageResult): boolean =>
  app.status === "unavailable" ||
  app.status === "permission" ||
  app.status === "missing" ||
  app.status === "mismatch" ||
  app.status === "failed";

/** Resolves true once `ready` holds, or false when `timeoutMs` passes first. */
export async function waitUntil(
  ready: () => boolean,
  {
    timeoutMs,
    intervalMs = 1_000,
    sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)),
  }: {
    readonly timeoutMs: number;
    readonly intervalMs?: number;
    readonly sleep?: (ms: number) => Promise<void>;
  },
): Promise<boolean> {
  for (let waited = 0; ; waited += intervalMs) {
    if (ready()) return true;
    if (waited >= timeoutMs) return false;
    await sleep(intervalMs);
  }
}
