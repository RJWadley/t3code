import type { EnvironmentId } from "@t3tools/contracts/baseSchemas";
import type { ExecutionEnvironmentCapabilities } from "@t3tools/contracts/environment";
import type { ServerConfig } from "@t3tools/contracts/server";
import {
  cliReleaseChannelOf,
  isPersonalReleaseVersion,
  shortReleaseVersion,
} from "@t3tools/shared/cliRelease";
import { compareSemverVersions } from "@t3tools/shared/semver";
import { mSource, msg, part, plural, type M } from "gt-i18n";

import { managedNightlyDeniedMessage, managedUpdatesDenial } from "./contractLabels.ts";
import type { EnvironmentPresentation } from "./connection/presentation.ts";
import { refusedUpdateReason, type ServerUpdateState } from "./state/server.ts";

interface ManagedConfig {
  readonly managedPolicy?: ServerConfig["managedPolicy"];
  readonly refusedUpdates?: NonNullable<ServerConfig["refusedUpdates"]>;
  readonly latestRelease?: NonNullable<ServerConfig["latestRelease"]>;
}

/**
 * The release a server's own feed offers it, for servers that read one (a personal fork's
 * releases are not on the upstream index). The newer version, null when it is current, or
 * undefined when the server does not say and the caller should look upstream as usual.
 */
export function advertisedServerUpdate(
  config: Pick<ManagedConfig, "latestRelease"> | null | undefined,
  runningVersion: string,
): string | null | undefined {
  const latest = config?.latestRelease?.version;
  if (latest === undefined) return undefined;
  return cliReleaseChannelOf(latest) === cliReleaseChannelOf(runningVersion) &&
    compareSemverVersions(latest, runningVersion) > 0
    ? latest
    : null;
}

export interface UpdatableMachine {
  readonly environmentId: EnvironmentId;
  readonly label: string;
  readonly serverConfig:
    | ({ readonly environment: ServerConfig["environment"] } & ManagedConfig)
    | null;
  readonly connected: boolean;
  /** Why the connection is down, when it says, in the active language. */
  readonly connectionError?: string | null;
  /** The saved connection is switched off in Settings, so it never connects. */
  readonly turnedOff?: boolean;
  readonly canMaintain: boolean;
  readonly updateState: ServerUpdateState;
}

/** One saved environment as `updateServers` reads it. */
export function updatableMachine(
  { entry, connection, serverConfig }: EnvironmentPresentation,
  state: Pick<UpdatableMachine, "canMaintain" | "updateState">,
): UpdatableMachine {
  return {
    environmentId: entry.target.environmentId,
    label: entry.target.label,
    serverConfig,
    connected: entry.enabled && connection.phase === "connected",
    turnedOff: !entry.enabled,
    ...state,
  };
}

// Desktop servers without the desktop control fd (older apps, WSL backends: wsl.exe cannot pass
// fds) cannot be updated from here, and their desktop app is not necessarily the stale part.
export const UPDATE_ON_THAT_MACHINE = msg("update T3 Code on that machine");

export function machineUnavailableReason(
  machine: UpdatableMachine,
  resolve: M = mSource,
): string | null {
  if (machine.turnedOff === true) {
    return resolve(
      msg({ context: "why a server update was skipped: its saved connection is off" })`turned off`,
    );
  }
  if (!machine.connected) return machine.connectionError ?? resolve(msg("not connected"));
  if (machine.serverConfig === null)
    return resolve(
      msg({
        context: "why a server update was skipped: its settings have not arrived yet",
      })`still loading`,
    );
  if (!machine.canMaintain) return resolve(msg("no permission"));
  if (machine.updateState.status === "running") return resolve(msg("already updating"));
  return null;
}

/**
 * The server refuses these with the same message; say so before the run instead of after.
 * `targetVersion` is undefined when the server picks its own version, as desktop apps do.
 */
export function managedMachineUpdateDenial(
  config: ManagedConfig,
  targetVersion: string | undefined,
  resolve: M = mSource,
): string | undefined {
  const policy = config.managedPolicy;
  return (
    managedUpdatesDenial(policy, resolve) ??
    (policy !== undefined &&
    policy.limits?.updates?.allowNightly === false &&
    targetVersion !== undefined &&
    cliReleaseChannelOf(targetVersion) !== "stable"
      ? managedNightlyDeniedMessage(policy.organization, resolve)
      : undefined)
  );
}

/** Why this machine's server can't be moved to `targetVersion` from here, or null. */
export function serverUpdateSkipReason(
  machine: UpdatableMachine,
  targetVersion: string,
  resolve: M = mSource,
): string | null {
  const config = machine.serverConfig;
  const unavailable = machineUnavailableReason(machine, resolve);
  if (config === null || unavailable !== null) return unavailable ?? resolve(msg("not connected"));
  const { serverSelfUpdate, desktopAppUpdate } = config.environment.capabilities;
  const denial = managedMachineUpdateDenial(
    config,
    serverSelfUpdate === "desktop-managed" ? undefined : targetVersion,
    resolve,
  );
  if (denial !== undefined) return denial;
  if (serverSelfUpdate === undefined) return resolve(msg("needs a manual update"));
  return serverSelfUpdate === "desktop-managed" && desktopAppUpdate !== true
    ? resolve(UPDATE_ON_THAT_MACHINE)
    : null;
}

/**
 * What to answer for a server without asking the upstream release index: the newer release its
 * own feed offers, or null when it is current. A personal build whose feed is not read yet gets
 * null too, since upstream knows nothing of its releases. undefined means to look upstream as
 * usual, which is every other server.
 */
export function serverUpdateLookup(
  config: Pick<ManagedConfig, "latestRelease"> | null | undefined,
  runningVersion: string,
): string | null | undefined {
  const advertised = advertisedServerUpdate(config, runningVersion);
  // Not `??`: null is an answer (current), and only undefined means nothing was said.
  if (advertised !== undefined) return advertised;
  return isPersonalReleaseVersion(runningVersion) ? null : undefined;
}

export interface PersonalAppUpdateSource {
  readonly environmentId: EnvironmentId;
  readonly label: string;
  /**
   * The newest release this server's own feed lists, or null when it has not told us yet (it just
   * restarted). Such a server is still worth asking: the installer checks the real version.
   */
  readonly version: string | null;
}

export type PersonalAppUpdatePlan =
  /** No server that reads the personal feed is connected and answering, so nothing was checked. */
  | { readonly _tag: "offline" }
  /** Servers that read the feed answered, and none lists a release newer than the app. */
  | { readonly _tag: "current" }
  /** Servers that read the feed list a newer release but this connection may not fetch it. */
  | { readonly _tag: "no-permission"; readonly labels: ReadonlyArray<string> }
  /**
   * Connected feed servers with a newer app, newest first, then those that have not read their feed
   * yet. Each may still refuse to serve it (the one that advertises the newest app may not be the
   * one that has the file), so every one is worth trying in turn.
   */
  | {
      readonly _tag: "available";
      readonly sources: ReadonlyArray<PersonalAppUpdateSource>;
      /** Known feed servers this connection may fetch from that are not connected right now. */
      readonly reconnecting: ReadonlyArray<PersonalAppUpdateSource>;
    };

/**
 * Which servers the personal Android app can be fetched from. Servers that have not read their feed
 * are asked only once a newer app is known, and never prove the app current. `pending` servers
 * (not reachable earlier in this run) are asked once back, whatever their stale cached release says.
 */
export function planPersonalAppUpdate(
  machines: ReadonlyArray<UpdatableMachine>,
  appVersion: string,
  pending: ReadonlySet<EnvironmentId> = new Set(),
): PersonalAppUpdatePlan {
  const sources: PersonalAppUpdateSource[] = [];
  const retry: PersonalAppUpdateSource[] = [];
  const unread: PersonalAppUpdateSource[] = [];
  const reconnecting: PersonalAppUpdateSource[] = [];
  const denied: string[] = [];
  let answered = false;
  for (const machine of machines) {
    const config = machine.serverConfig;
    if (
      machine.turnedOff === true ||
      config === null ||
      !isPersonalReleaseVersion(config.environment.serverVersion)
    ) {
      continue;
    }
    const { environmentId, label } = machine;
    const latest = config.latestRelease?.version;
    const newer = latest !== undefined && compareSemverVersions(latest, appVersion) > 0;
    const source = { environmentId, label, version: newer ? latest : null };
    if (!machine.connected) {
      // Probably restarting, as a server updated by this run is. Its cached release and access
      // are from before, so neither rules it out of the wait; both are checked once it is back.
      reconnecting.push(source);
      continue;
    }
    if (pending.has(environmentId)) {
      if (machine.canMaintain) retry.push(source);
      continue;
    }
    if (latest === undefined) {
      if (machine.canMaintain) unread.push(source);
      continue;
    }
    answered = true;
    if (!newer) continue;
    if (!machine.canMaintain) denied.push(label);
    else sources.push(source);
  }
  sources.sort((a, b) => compareSemverVersions(b.version ?? "", a.version ?? ""));
  // Servers that have not said are asked only when a newer app is known to exist in this run.
  const newerKnown = sources.length > 0 || denied.length > 0 || pending.size > 0;
  const all = [...sources, ...retry, ...(newerKnown ? unread : [])];
  if (all.length > 0) return { _tag: "available", sources: all, reconnecting };
  if (denied.length > 0) return { _tag: "no-permission", labels: denied };
  return answered ? { _tag: "current" } : { _tag: "offline" };
}

/** Whether the server can install an update itself, or have its desktop app do it. */
export const supportsServerUpdate = ({
  serverSelfUpdate,
  desktopAppUpdate,
}: Pick<ExecutionEnvironmentCapabilities, "serverSelfUpdate" | "desktopAppUpdate">): boolean =>
  serverSelfUpdate !== undefined &&
  (serverSelfUpdate !== "desktop-managed" || desktopAppUpdate === true);

export interface ServerUpdatePlanEntry {
  readonly environmentId: EnvironmentId;
  readonly label: string;
  readonly targetVersion: string;
}

export interface ServerUpdateIssue {
  readonly label: string;
  readonly reason: string;
}

export interface UpdateServersResult {
  readonly updated: number;
  readonly issues: ReadonlyArray<ServerUpdateIssue>;
}

interface FindUpdateSteps {
  /** The newest release on `version`'s channel, or null when it is current. */
  readonly findUpdate: (version: string) => Promise<string | null>;
  readonly errorText: (error: unknown) => string;
}

/**
 * The connected servers with a newer release on their own channel, and those that can't take it.
 * Machines that are off or offline are left out: whether they have an update is unknown.
 */
export async function findServerUpdates(
  machines: ReadonlyArray<UpdatableMachine>,
  steps: FindUpdateSteps,
  resolve: M = mSource,
): Promise<{
  readonly plan: ReadonlyArray<ServerUpdatePlanEntry>;
  readonly issues: ReadonlyArray<ServerUpdateIssue>;
}> {
  const issues: ServerUpdateIssue[] = [];
  const plan: ServerUpdatePlanEntry[] = [];
  const lookups = new Map<string, Promise<string | null>>();
  await Promise.all(
    machines.map(async (machine) => {
      const version = machine.serverConfig?.environment.serverVersion;
      if (!machine.connected || version === undefined) return;
      // A server that reads its own feed answers for itself; the rest share one upstream lookup.
      const advertised = serverUpdateLookup(machine.serverConfig, version);
      const lookup =
        advertised !== undefined
          ? Promise.resolve(advertised)
          : (lookups.get(version) ?? steps.findUpdate(version));
      if (advertised === undefined) lookups.set(version, lookup);
      const { environmentId, label } = machine;
      try {
        const targetVersion = await lookup;
        if (targetVersion === null) return;
        const reason =
          serverUpdateSkipReason(machine, targetVersion, resolve) ??
          refusedUpdateReason(machine.serverConfig, targetVersion);
        if (reason === null) plan.push({ environmentId, label, targetVersion });
        else issues.push({ label, reason });
      } catch (error) {
        issues.push({ label, reason: steps.errorText(error) });
      }
    }),
  );
  return { plan, issues };
}

/** Changes when `findServerUpdates` may answer differently, so a list knows when to look again. */
export const serverUpdatesKey = (machines: ReadonlyArray<UpdatableMachine>): string =>
  JSON.stringify(
    machines.flatMap(({ environmentId, connected, canMaintain, serverConfig, updateState }) =>
      connected && serverConfig !== null
        ? [
            [
              environmentId,
              serverConfig.environment.serverVersion,
              canMaintain,
              updateState.status === "running",
              serverConfig.refusedUpdates ?? null,
              serverConfig.managedPolicy ?? null,
              serverConfig.latestRelease ?? null,
            ],
          ]
        : [],
    ),
  );

/** The line over the list when servers are behind, or null. */
export function serverUpdatesText(
  plan: ReadonlyArray<ServerUpdatePlanEntry>,
  resolve: M = mSource,
): { readonly title: string; readonly line: string | null } | null {
  const [first] = plan;
  if (first === undefined) return null;
  const count = plan.length;
  return {
    title: resolve(
      msg`${plural(
        { count },
        {
          one: part`${{ count }} machine can update`,
          other: part`${{ count }} machines can update`,
        },
      )}`,
    ),
    line: plan.every(({ targetVersion }) => targetVersion === first.targetVersion)
      ? resolve(msg`To ${{ version: shortReleaseVersion(first.targetVersion) }}`)
      : null,
  };
}

/** Updates every server `findServerUpdates` finds. Resolves null when declined. */
export async function updateServers(
  machines: ReadonlyArray<UpdatableMachine>,
  steps: FindUpdateSteps & {
    readonly confirm: (servers: ReadonlyArray<ServerUpdatePlanEntry>) => Promise<boolean>;
    /** The version it runs by now: another client may have updated it since the plan was made. */
    readonly runningVersion: (environmentId: EnvironmentId) => string | undefined;
    /** Resolves the failure to show, or null once updated. */
    readonly update: (server: ServerUpdatePlanEntry) => Promise<string | null>;
  },
  resolve: M = mSource,
): Promise<UpdateServersResult | null> {
  const found = await findServerUpdates(machines, steps, resolve);
  const { plan } = found;
  const issues = [...found.issues];
  if (plan.length === 0) return { updated: 0, issues };
  if (!(await steps.confirm(plan))) return null;
  const due = plan.filter(({ environmentId, targetVersion }) => {
    const running = steps.runningVersion(environmentId);
    return running === undefined || compareSemverVersions(running, targetVersion) < 0;
  });
  const failures = await Promise.all(due.map((server) => steps.update(server)));
  failures.forEach((reason, index) => {
    if (reason !== null) issues.push({ label: due[index]!.label, reason });
  });
  return { updated: failures.filter((reason) => reason === null).length, issues };
}

/** The line under the list once a run ended, and what a tap on its problem shows. */
export function updateServersResultText(
  { updated, issues }: UpdateServersResult,
  resolve: M = mSource,
): { readonly summary: string | null; readonly problem: string | null; readonly details: string } {
  const count = issues.length;
  return {
    summary:
      updated > 0
        ? resolve(
            msg`${plural(
              { count: updated },
              {
                one: part`Updated ${{ count: updated }} server.`,
                other: part`Updated ${{ count: updated }} servers.`,
              },
            )}`,
          )
        : count === 0
          ? resolve(msg("Connected servers are up to date."))
          : null,
    problem:
      count === 0
        ? null
        : count === 1
          ? resolve(msg`${{ environment: issues[0]!.label }} was not updated`)
          : resolve(
              msg`${plural(
                { count },
                {
                  one: part`${{ count }} server was not updated`,
                  other: part`${{ count }} servers were not updated`,
                },
              )}`,
            ),
    details: issues.map(({ label, reason }) => `${label}: ${reason}`).join("\n"),
  };
}
