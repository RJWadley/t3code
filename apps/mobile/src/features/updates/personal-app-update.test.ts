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

/** The fake clock's reading, so elapsed time is read without the wall clock. */
const elapsedClock = () => vi.getMockedSystemTime()?.getTime() ?? 0;

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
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

  describe("when the server that lists the newest app cannot serve it", () => {
    // Windows ("computer") advertises the newest build but has no update folder, while WSL has the
    // file. WSL has just been restarted by this run, so it may not have told us its release yet.
    const windows = () => server("computer", "0.2.105");
    const wslLink = "https://wsl.example/api/assets/t/t3-personal.apk";
    const windowsRefuses = async (environmentId: string) => {
      if (environmentId === "computer") throw refusal;
      return wslLink;
    };

    it("asks a connected feed server that has not read its feed yet, instead of giving up", async () => {
      const { deps: d, installed } = deps([windows(), server("wsl", undefined)], {
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
      });

      expect(await updatePersonalApp(d)).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("waits for a restarted server to come back and then takes the app from it", async () => {
      let wslBack = false;
      // WSL looks connected, but its restarted connection does not answer until a few seconds in.
      const { deps: d, installed } = deps([windows(), server("wsl", "0.2.105")], {
        mintLink: async (environmentId) => {
          if (environmentId === "computer") throw refusal;
          return wslBack ? wslLink : null;
        },
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(5_000);
      wslBack = true;
      await vi.advanceTimersByTimeAsync(5_000);

      expect(await outcome).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("names the server that never answered next to the one that refused", async () => {
      const { deps: d, installed } = deps([windows(), server("wsl", "0.2.105")], {
        mintLink: async (environmentId) => {
          if (environmentId === "computer") throw refusal;
          return null;
        },
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(60_000);

      expect(await outcome).toEqual({
        status: "unavailable",
        problems: [
          { label: "computer", reason: "refused", refusal },
          { label: "wsl", reason: "unreachable" },
        ],
      });
      expect(installed).toEqual([]);
    });

    it("never installs an older app: the installer's answer that this one is current ends the run", async () => {
      // Nothing newer than this app is listed, so nothing is fetched at all.
      const none = deps([windows(), server("wsl", undefined)], { appVersion: "0.2.105" });
      expect(await updatePersonalApp(none.deps)).toEqual({ status: "current" });
      expect(none.minted).toEqual([]);

      // The server that had not said yet only has an older build. That is not "current" while a
      // newer app that failed is known: the failure is reported, never hidden.
      const older = deps([server("computer", "0.2.106"), server("wsl", undefined)], {
        mintLink: windowsRefuses,
        appVersion: "0.2.105",
        install: vi.fn(async () => "current" as const),
      });
      expect(await updatePersonalApp(older.deps)).toEqual({
        status: "unavailable",
        problems: [{ label: "computer", reason: "refused", refusal }],
      });
      expect(older.deps.install).toHaveBeenCalledTimes(1);
    });

    it("never downloads from a server that has not said, when no newer app is advertised in the run", async () => {
      // Only silent servers: not checked, nothing fetched.
      const alone = deps([server("wsl", undefined)], { appVersion: "0.2.105" });
      expect(await updatePersonalApp(alone.deps)).toEqual({ status: "offline" });
      expect(alone.minted).toEqual([]);
      expect(alone.deps.install).not.toHaveBeenCalled();

      // A server that said it is current, next to one that has not said: still nothing fetched.
      const beside = deps([server("mac", "0.2.105"), server("wsl", undefined)], {
        appVersion: "0.2.105",
      });
      expect(await updatePersonalApp(beside.deps)).toEqual({ status: "current" });
      expect(beside.minted).toEqual([]);
      expect(beside.deps.install).not.toHaveBeenCalled();

      // Connected to a server that is reconnecting with a newer release changes neither.
      const reconnecting = deps(
        [server("wsl", undefined), server("mac", "0.2.106", { connected: false })],
        { appVersion: "0.2.105" },
      );
      expect(await updatePersonalApp(reconnecting.deps)).toEqual({ status: "offline" });
      expect(reconnecting.minted).toEqual([]);
    });

    it("goes on to the remaining servers when one lists a newer app but serves only the current one", async () => {
      const links: Record<string, string> = {
        mac: "https://mac.example/a/t3-personal.apk",
        wsl: wslLink,
      };
      const { deps: d } = deps([server("mac", "0.2.106"), server("wsl", "0.2.105")], {
        mintLink: async (environmentId) => links[environmentId] ?? null,
        appVersion: "0.2.102",
        install: vi.fn(async (url: string): Promise<"current" | "prompted"> => {
          return url === links.mac ? "current" : "prompted";
        }),
      });

      expect(await updatePersonalApp(d)).toEqual({ status: "prompted" });
      expect(d.install).toHaveBeenCalledTimes(2);
      expect(d.install).toHaveBeenLastCalledWith(links.wsl);
    });

    it("waits for a feed server that is not connected yet, as the restarted WSL is, and uses it", async () => {
      let wslConnected = false;
      const { deps: d, installed } = deps([], {
        // The connection state is read again each time: WSL's saved settings stay, it reconnects.
        machines: () => [windows(), server("wsl", "0.2.105", { connected: wslConnected })],
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(7_000);
      wslConnected = true;
      await vi.advanceTimersByTimeAsync(7_000);

      expect(await outcome).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("keeps what it learned when a later look at the servers is different", async () => {
      // Windows refused and WSL is not answering. Then Windows drops out and an older server shows
      // up as current: that must not turn a failed update into "the app is up to date".
      let looks = 0;
      const { deps: d, installed } = deps([], {
        machines: () =>
          looks++ === 0
            ? [windows(), server("wsl", "0.2.105")]
            : [
                server("computer", "0.2.105", { connected: false }),
                server("old", "0.2.100"),
                server("wsl", "0.2.105", { connected: false }),
              ],
        mintLink: async (environmentId) => {
          if (environmentId === "computer") throw refusal;
          return null;
        },
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(90_000);

      expect(await outcome).toEqual({
        status: "unavailable",
        problems: [
          { label: "computer", reason: "refused", refusal },
          { label: "wsl", reason: "unreachable" },
        ],
      });
      expect(installed).toEqual([]);
    });

    it("gives servers the whole reconnect window after the first pass, however long that took", async () => {
      const start = elapsedClock();
      const { deps: d, installed } = deps([windows(), server("wsl", "0.2.105")], {
        mintLink: async (environmentId) => {
          if (environmentId === "computer") throw refusal;
          // Silent for 40 s: longer than the window itself, so only a window that starts after the
          // first pass (20 s link timeout) can still catch it.
          return elapsedClock() - start >= 40_000 ? wslLink : new Promise<string | null>(() => {});
        },
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(120_000);

      expect(await outcome).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("never cuts an install short, and asks for no new link once the window is over", async () => {
      const download = deferred<"prompted">();
      const slowInstall = deps([windows(), server("wsl", "0.2.105")], {
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
        install: () => download.promise,
      });
      const slow = updatePersonalApp(slowInstall.deps);
      // The download runs far past the 30 s window and is still waited for.
      await vi.advanceTimersByTimeAsync(120_000);
      download.resolve("prompted");
      expect(await slow).toEqual({ status: "prompted" });

      // WSL answers only after the first pass; its link is expired once the download is checked,
      // which is after the window: no second link is asked for.
      const start = elapsedClock();
      const check = deferred<"missing">();
      let wslLinks = 0;
      const late = deps([windows(), server("wsl", "0.2.105")], {
        mintLink: async (environmentId) => {
          if (environmentId === "computer") throw refusal;
          if (elapsedClock() - start < 20_000) return null;
          wslLinks += 1;
          return wslLink;
        },
        appVersion: "0.2.102",
        install: () => check.promise,
      });
      const expired = updatePersonalApp(late.deps);
      await vi.advanceTimersByTimeAsync(120_000);
      check.resolve("missing");
      expect(await expired).toEqual({
        status: "missing",
        problems: [
          { label: "computer", reason: "refused", refusal },
          { label: "wsl", reason: "expired" },
        ],
      });
      expect(wslLinks).toBe(1);
    });

    it("tries a server that reconnects unread when the refusing one drops and another reports the installed version", async () => {
      let looks = 0;
      const { deps: d, installed } = deps([], {
        machines: () =>
          looks++ === 0
            ? [windows(), server("wsl", "0.2.105")]
            : [
                server("computer", "0.2.105", { connected: false }),
                server("third", "0.2.102"),
                server("wsl", undefined),
              ],
        mintLink: async (environmentId) => {
          if (environmentId === "computer") throw refusal;
          // WSL answers only once it is back, after the first pass found it silent.
          return looks > 1 && environmentId === "wsl" ? wslLink : null;
        },
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(60_000);

      expect(await outcome).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("waits for a disconnected server whose cached release is the installed one, after a refusal", async () => {
      let wslConnected = false;
      const { deps: d, installed } = deps([], {
        machines: () => [windows(), server("wsl", "0.2.102", { connected: wslConnected })],
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(7_000);
      wslConnected = true;
      await vi.advanceTimersByTimeAsync(7_000);

      expect(await outcome).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("keeps checking access on the reconnected session: no link is asked for before it may maintain", async () => {
      // WSL reconnects, but its new session has no maintain scope yet.
      let wsl: Partial<UpdatableMachine> = { connected: false };
      const {
        deps: d,
        installed,
        minted,
      } = deps([], {
        machines: () => [windows(), server("wsl", "0.2.105", wsl)],
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
      });
      const wslMinted = () => minted.filter((id) => id === "wsl").length;

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(4_000);
      wsl = { connected: true, canMaintain: false };
      await vi.advanceTimersByTimeAsync(4_000);
      expect(wslMinted()).toBe(0);
      wsl = { connected: true, canMaintain: true };
      await vi.advanceTimersByTimeAsync(7_000);

      expect(await outcome).toEqual({ status: "prompted" });
      expect(installed).toEqual([wslLink]);
    });

    it("says the connection may not update the app when the reconnected server never allows it", async () => {
      let wsl: Partial<UpdatableMachine> = { connected: false };
      const { deps: d, installed } = deps([], {
        machines: () => [windows(), server("wsl", "0.2.105", wsl)],
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
      });

      const outcome = updatePersonalApp(d);
      await vi.advanceTimersByTimeAsync(4_000);
      wsl = { connected: true, canMaintain: false };
      await vi.advanceTimersByTimeAsync(60_000);

      expect(await outcome).toEqual({
        status: "unavailable",
        problems: [
          { label: "computer", reason: "refused", refusal },
          { label: "wsl", reason: "no-permission" },
        ],
      });
      expect(installed).toEqual([]);
    });

    it("does not wait when every server is silent and none refused", async () => {
      const { deps: d } = deps([server("wsl", undefined), server("mac", "0.2.105")], {
        mintLink: async () => null,
        appVersion: "0.2.102",
      });

      // No timers advance: a wait here would never end.
      expect(await updatePersonalApp(d)).toEqual({ status: "offline" });
    });

    it("fetches nothing when no connected server lists a newer app, whoever is reconnecting", async () => {
      const { deps: d, minted } = deps(
        [server("computer", "0.2.102"), server("wsl", "0.2.105", { connected: false })],
        { appVersion: "0.2.102" },
      );

      expect(await updatePersonalApp(d)).toEqual({ status: "current" });
      expect(minted).toEqual([]);
    });

    it("still refuses an app that is not this one, from the server that had not said yet", async () => {
      const { deps: d } = deps([windows(), server("wsl", undefined)], {
        mintLink: windowsRefuses,
        appVersion: "0.2.102",
        install: async () => "mismatch",
      });

      expect(await updatePersonalApp(d)).toEqual({
        status: "mismatch",
        problems: [
          { label: "computer", reason: "refused", refusal },
          { label: "wsl", reason: "mismatch" },
        ],
      });
    });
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
