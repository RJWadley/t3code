import { EnvironmentId } from "@t3tools/contracts/baseSchemas";
import { describe, expect, it } from "vite-plus/test";

import {
  findServerUpdates,
  planPersonalAppUpdate,
  serverUpdateLookup,
  serverUpdatesKey,
  updateServers,
  updateServersResultText,
  type UpdatableMachine,
} from "./updateServers.ts";

function machine(
  id: string,
  serverVersion: string,
  overrides: Partial<UpdatableMachine> & { readonly selfUpdate?: "boot-service" | null } = {},
): UpdatableMachine {
  const { selfUpdate = "boot-service", ...rest } = overrides;
  return {
    environmentId: EnvironmentId.make(id),
    label: id,
    serverConfig: {
      environment: {
        serverVersion,
        capabilities: {
          repositoryIdentity: true,
          ...(selfUpdate === null ? {} : { serverSelfUpdate: selfUpdate }),
        },
      } as NonNullable<UpdatableMachine["serverConfig"]>["environment"],
    },
    connected: true,
    canMaintain: true,
    updateState: { status: "idle" },
    ...rest,
  };
}

describe("updateServers", () => {
  it("moves each server along its own channel and reports the ones it could not update", async () => {
    const newest: Record<string, string | null> = {
      "2.0.0": "2.1.0",
      "2.1.0": null,
      "2.2.0-nightly.20261201.1": "2.2.0-nightly.20261202.1",
    };
    const asked: string[][] = [];
    const result = await updateServers(
      [
        machine("stable", "2.0.0"),
        machine("nightly", "2.2.0-nightly.20261201.1"),
        machine("current", "2.1.0"),
        machine("offline", "2.0.0", { connected: false }),
        machine("manual", "2.0.0", { selfUpdate: null }),
        machine("viewer", "2.0.0", { canMaintain: false }),
        machine("fails", "2.0.0"),
        machine("raced", "2.0.0"),
      ],
      {
        findUpdate: async (version) => newest[version] ?? null,
        confirm: async (servers) => {
          asked.push(servers.map(({ label, targetVersion }) => `${label} ${targetVersion}`));
          return true;
        },
        // Another client updated this one while the question was open.
        runningVersion: (environmentId) => (environmentId === "raced" ? "2.1.0" : "2.0.0"),
        update: async ({ label }) =>
          label === "fails" || label === "raced" ? "not a newer version" : null,
        errorText: String,
      },
    );

    expect(asked.map((servers) => servers.toSorted())).toEqual([
      ["fails 2.1.0", "nightly 2.2.0-nightly.20261202.1", "raced 2.1.0", "stable 2.1.0"],
    ]);
    expect(result?.updated).toBe(2);
    expect(updateServersResultText(result!)).toMatchObject({
      summary: "Updated 2 servers.",
      problem: "3 servers were not updated",
    });
    expect(result?.issues.map(({ label }) => label).toSorted()).toEqual([
      "fails",
      "manual",
      "viewer",
    ]);
  });

  it("takes the release a server reads from its own feed, and never asks upstream for it", async () => {
    const withLatest = (id: string, serverVersion: string, latest: string | undefined) => {
      const base = machine(id, serverVersion);
      return {
        ...base,
        serverConfig: {
          ...base.serverConfig!,
          ...(latest === undefined ? {} : { latestRelease: { version: latest } }),
        },
      };
    };
    const asked: string[] = [];
    const found = await findServerUpdates(
      [
        withLatest("fork-behind", "0.2.4", "0.2.7"),
        withLatest("fork-current", "0.2.7", "0.2.7"),
        // The feed is behind this server, as when a release was pulled.
        withLatest("fork-ahead", "0.2.9", "0.2.7"),
        // Not a track this server follows.
        withLatest("fork-other-track", "0.2.4", "0.3.0-nightly.20261201.1"),
        // Its feed has not been read yet; upstream cannot know its releases, so nothing is asked.
        withLatest("fork-unread", "0.2.4", undefined),
        withLatest("stock", "2.0.0", undefined),
      ],
      {
        findUpdate: async (version) => {
          asked.push(version);
          return "2.1.0";
        },
        errorText: String,
      },
    );

    expect(
      found.plan.map(({ label, targetVersion }) => `${label} ${targetVersion}`).toSorted(),
    ).toEqual(["fork-behind 0.2.7", "stock 2.1.0"]);
    expect(asked).toEqual(["2.0.0"]);
    expect(found.issues).toEqual([]);
  });

  it("tells a current feed from no answer: only no answer on a stock server asks upstream", () => {
    const at = (latestRelease?: { version: string }) => ({ latestRelease }) as never;
    // Current (null) and newer (version) are answers, for any server that reports them.
    expect(serverUpdateLookup(at({ version: "1.2.0" }), "1.2.0")).toBeNull();
    expect(serverUpdateLookup(at({ version: "1.3.0" }), "1.2.0")).toBe("1.3.0");
    expect(serverUpdateLookup(at({ version: "0.2.7" }), "0.2.7")).toBeNull();
    // Nothing reported: stock and mirror-configured servers ask upstream as before.
    expect(serverUpdateLookup(at(), "1.2.0")).toBeUndefined();
    expect(serverUpdateLookup(null, "1.2.0")).toBeUndefined();
    expect(serverUpdateLookup(at(), "0.1.18")).toBeUndefined();
    // A personal build that has not read its feed is never sent upstream.
    expect(serverUpdateLookup(at(), "0.2.4")).toBeNull();
    expect(serverUpdateLookup(null, "0.2.4")).toBeNull();
  });

  it("looks again when a server reports a newer release", () => {
    const base = machine("fork", "0.2.4");
    const key = (latest?: string) =>
      serverUpdatesKey([
        {
          ...base,
          serverConfig: {
            ...base.serverConfig!,
            ...(latest === undefined ? {} : { latestRelease: { version: latest } }),
          },
        },
      ]);
    expect(key("0.2.5")).not.toBe(key());
    expect(key("0.2.5")).not.toBe(key("0.2.6"));
    expect(key("0.2.5")).toBe(key("0.2.5"));
  });

  describe("planPersonalAppUpdate", () => {
    const withFeed = (
      id: string,
      latest: string | undefined,
      overrides: Partial<UpdatableMachine> = {},
    ) => {
      const base = machine(id, "0.2.100", overrides);
      return latest === undefined || base.serverConfig === null
        ? base
        : { ...base, serverConfig: { ...base.serverConfig, latestRelease: { version: latest } } };
    };

    it("offers the newest feed server first, whichever server is selected, and skips stock servers", () => {
      const plan = planPersonalAppUpdate(
        [
          machine("stock", "2.6.3"),
          withFeed("mac", "0.2.101"),
          withFeed("wsl", "0.2.103"),
          withFeed("current", "0.2.100"),
        ],
        "0.2.100",
      );
      expect(plan).toEqual({
        _tag: "available",
        sources: [
          { environmentId: EnvironmentId.make("wsl"), label: "wsl", version: "0.2.103" },
          { environmentId: EnvironmentId.make("mac"), label: "mac", version: "0.2.101" },
        ],
      });
    });

    it("never calls an unanswered app current: off, disconnected and silent servers are not checked", () => {
      const silent = withFeed("silent", undefined);
      expect(planPersonalAppUpdate([], "0.2.100")).toEqual({ _tag: "offline" });
      expect(
        planPersonalAppUpdate(
          [
            withFeed("down", "0.2.101", { connected: false }),
            withFeed("off", "0.2.101", { turnedOff: true }),
            silent,
          ],
          "0.2.100",
        ),
      ).toEqual({ _tag: "offline" });
      expect(planPersonalAppUpdate([withFeed("wsl", "0.2.100")], "0.2.100")).toEqual({
        _tag: "current",
      });
    });

    it("says so when the only feed server is one this connection may not fetch from", () => {
      expect(
        planPersonalAppUpdate([withFeed("wsl", "0.2.101", { canMaintain: false })], "0.2.100"),
      ).toEqual({ _tag: "no-permission", labels: ["wsl"] });
    });
  });
});
