import { EnvironmentId } from "@t3tools/contracts/baseSchemas";
import type { UpdatableMachine } from "@t3tools/client-runtime/update-servers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";

import { updatePersonalApp, type PersonalAppUpdateDeps } from "./personal-app-update";

function server(
  id: string,
  latest: string | undefined,
  overrides: Partial<UpdatableMachine> = {},
  serverVersion = "0.2.100",
): UpdatableMachine {
  return {
    environmentId: EnvironmentId.make(id),
    label: id,
    serverConfig: {
      environment: { serverVersion, capabilities: {} } as NonNullable<
        UpdatableMachine["serverConfig"]
      >["environment"],
      ...(latest === undefined ? {} : { latestRelease: { version: latest } }),
    },
    connected: true,
    canMaintain: true,
    updateState: { status: "idle" },
    ...overrides,
  };
}

const refusal = { _tag: "AssetPersonalUpdateUnavailableError", reason: "not-enabled" };

function deps(
  machines: ReadonlyArray<UpdatableMachine>,
  overrides: Partial<PersonalAppUpdateDeps> = {},
) {
  const minted: string[] = [];
  const installed: string[] = [];
  const result: PersonalAppUpdateDeps = {
    machines: () => machines,
    appVersion: "0.2.100",
    mintLink: vi.fn(async (environmentId: string) => {
      minted.push(environmentId);
      return `https://${environmentId}.example/api/assets/token-${minted.length}/t3-personal.apk`;
    }),
    isRefusal: (error) => error === refusal,
    install: vi.fn(async (url: string) => {
      installed.push(url);
      return "prompted" as const;
    }),
    ...overrides,
  };
  return { deps: result, minted, installed };
}

describe("updatePersonalApp", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("takes the app from the feed server that lists the newest one, however servers are selected", async () => {
    const {
      deps: d,
      minted,
      installed,
    } = deps([
      server("mac", "0.2.101"),
      server("stock", undefined, {}, "2.6.3"),
      server("wsl", "0.2.103"),
    ]);

    expect(await updatePersonalApp(d)).toEqual({ status: "prompted" });
    expect(minted).toEqual(["wsl"]);
    expect(installed).toEqual(["https://wsl.example/api/assets/token-1/t3-personal.apk"]);
  });

  it("is not checked, and is not an error, when no feed server is connected", async () => {
    const { deps: d, minted } = deps([
      server("wsl", "0.2.103", { connected: false }),
      server("stock", undefined, {}, "2.6.3"),
    ]);

    expect(await updatePersonalApp(d)).toEqual({ status: "offline" });
    expect(minted).toEqual([]);
  });

  it("treats an unresponsive server like an unreachable one, within the link timeout", async () => {
    const { deps: d } = deps([server("wsl", "0.2.103")], {
      mintLink: () => new Promise<string | null>(() => {}),
      linkTimeoutMs: 5_000,
    });

    const outcome = updatePersonalApp(d);
    await vi.advanceTimersByTimeAsync(5_000);

    expect(await outcome).toEqual({ status: "offline" });
  });

  it("goes on to the next server when one is unreachable, and reports offline only if all are", async () => {
    const answers: Record<string, string | null> = {
      mac: null,
      wsl: "https://wsl.example/api/assets/t/t3-personal.apk",
    };
    const { deps: d, installed } = deps([server("mac", "0.2.104"), server("wsl", "0.2.103")], {
      mintLink: async (environmentId) => answers[environmentId] ?? null,
    });

    expect(await updatePersonalApp(d)).toEqual({ status: "prompted" });
    expect(installed).toEqual([answers.wsl]);

    answers.wsl = null;
    expect(await updatePersonalApp(d)).toEqual({ status: "offline" });
  });

  it("catches up on a later run once the server is back", async () => {
    let wslConnected = false;
    const { deps: d, installed } = deps([], {
      machines: () => [server("wsl", "0.2.103", { connected: wslConnected })],
    });

    expect((await updatePersonalApp(d)).status).toBe("offline");
    wslConnected = true;
    expect((await updatePersonalApp(d)).status).toBe("prompted");
    expect(installed).toHaveLength(1);
  });

  it("falls back to another server when one refuses, and says why if none serves the app", async () => {
    const mintLink = vi.fn(async (environmentId: string) => {
      if (environmentId === "mac") throw refusal;
      return "https://wsl.example/a/t3-personal.apk";
    });
    const first = deps([server("mac", "0.2.104"), server("wsl", "0.2.103")], { mintLink });
    expect(await updatePersonalApp(first.deps)).toEqual({ status: "prompted" });

    const none = deps([server("mac", "0.2.104")], {
      mintLink: async () => {
        throw refusal;
      },
    });
    expect(await updatePersonalApp(none.deps)).toEqual({
      status: "unavailable",
      problems: [{ label: "mac", reason: "refused", refusal }],
    });
    expect(none.installed).toEqual([]);
  });

  it("treats a failed connection as unreachable, not as a refusal", async () => {
    const { deps: d } = deps([server("wsl", "0.2.103")], {
      mintLink: async () => {
        throw new Error("socket closed");
      },
    });

    expect(await updatePersonalApp(d)).toEqual({ status: "offline" });
  });

  it("asks for a fresh link once when the first has expired, and reports it if that fails too", async () => {
    const urls: string[] = [];
    const results = ["missing", "prompted"] as const;
    const retried = deps([server("wsl", "0.2.103")], {
      install: async (url) => {
        urls.push(url);
        return results[urls.length - 1] ?? "unavailable";
      },
    });

    expect(await updatePersonalApp(retried.deps)).toEqual({ status: "prompted" });
    expect(retried.minted).toEqual(["wsl", "wsl"]);
    expect(new Set(urls).size).toBe(2);

    const expired = deps([server("wsl", "0.2.103")], { install: async () => "missing" });
    expect(await updatePersonalApp(expired.deps)).toEqual({
      status: "missing",
      problems: [{ label: "wsl", reason: "expired" }],
    });
    expect(expired.minted).toEqual(["wsl", "wsl"]);
  });

  it("never offers an app Android rejected, and keeps the reason", async () => {
    const { deps: d } = deps([server("wsl", "0.2.103")], { install: async () => "mismatch" });

    expect(await updatePersonalApp(d)).toEqual({
      status: "mismatch",
      problems: [{ label: "wsl", reason: "mismatch" }],
    });
  });

  it("reports an interrupted download and moves on to the next server", async () => {
    const outcomes = ["unavailable", "prompted"] as const;
    let call = 0;
    const { deps: d, minted } = deps([server("mac", "0.2.104"), server("wsl", "0.2.103")], {
      install: async () => outcomes[call++] ?? "unavailable",
    });

    expect(await updatePersonalApp(d)).toEqual({ status: "prompted" });
    expect(minted).toEqual(["mac", "wsl"]);
  });

  it("passes the installer's own answers through without calling them updates", async () => {
    for (const status of ["current", "permission"] as const) {
      const { deps: d } = deps([server("wsl", "0.2.103")], { install: async () => status });
      expect(await updatePersonalApp(d)).toEqual({ status });
    }
  });

  it("only calls the app current when a feed server answered that it is", async () => {
    expect(await updatePersonalApp(deps([server("wsl", "0.2.100")]).deps)).toEqual({
      status: "current",
    });
    expect(
      await updatePersonalApp(deps([server("wsl", "0.2.103")], { appVersion: null }).deps),
    ).toEqual({
      status: "unavailable",
    });
  });

  it("names the server whose connection may not update the app", async () => {
    const { deps: d, minted } = deps([server("wsl", "0.2.103", { canMaintain: false })]);

    expect(await updatePersonalApp(d)).toEqual({
      status: "unavailable",
      problems: [{ label: "wsl", reason: "no-permission" }],
    });
    expect(minted).toEqual([]);
  });
});
