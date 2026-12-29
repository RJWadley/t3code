// oxlint-disable effecttsgo/node-builtin-import -- Real keys, files and a temp install folder exercise the whole check, download, stage and hand-off path.
import * as NodeCrypto from "node:crypto";
import * as NodeFS from "node:fs";
import * as NodeOS from "node:os";
import * as NodePath from "node:path";
import * as Effect from "effect/Effect";
import { afterEach, beforeEach, describe, expect, it } from "@effect/vitest";
import { vi } from "vite-plus/test";

import { PERSONAL_INSTALL_ENV } from "../updates/personalInstallScripts.ts";
import { sha256Hex, type PersonalUpdatePlatform } from "../updates/personalUpdate.ts";
import {
  makePersonalElectronUpdater,
  type PersonalUpdaterOptions,
} from "./PersonalElectronUpdater.ts";

const { privateKey, publicKey } = NodeCrypto.generateKeyPairSync("ed25519");
const PUBLIC_KEY = publicKey.export({ format: "der", type: "spki" }).toString("base64");
const FEED = "https://feed.test/latest/download/";

interface Release {
  readonly files: Map<string, Uint8Array>;
}

function makeRelease(
  assets: Record<string, string>,
  options: { tamperSums?: boolean } = {},
): Release {
  const files = new Map<string, Uint8Array>();
  let sums = "";
  for (const [name, content] of Object.entries(assets)) {
    files.set(name, Buffer.from(content));
    sums += `${sha256Hex(Buffer.from(content))}  ${name}\n`;
  }
  const sumsBytes = Buffer.from(sums);
  files.set("SHA256SUMS", options.tamperSums ? Buffer.from(`${sums}\n`) : sumsBytes);
  files.set("SHA256SUMS.sig", NodeCrypto.sign(null, sumsBytes, privateKey));
  return { files };
}

let root: string;
beforeEach(() => {
  root = NodeFS.mkdtempSync(NodePath.join(NodeOS.tmpdir(), "personal-updater-"));
});
afterEach(() => {
  NodeFS.rmSync(root, { recursive: true, force: true });
});

function harness(
  release: Release,
  overrides: Partial<PersonalUpdaterOptions> & { platform?: PersonalUpdatePlatform } = {},
) {
  const platform = overrides.platform ?? "win32";
  const installDir = NodePath.join(root, "Programs", "T3-Personal-0.2.0");
  const execPath =
    platform === "win32"
      ? NodePath.join(installDir, "T3 Code (Beta).exe")
      : NodePath.join(root, "Applications", "T3 Personal.app", "Contents", "MacOS", "T3 Personal");
  NodeFS.mkdirSync(NodePath.dirname(execPath), { recursive: true });
  const events: Array<[string, unknown]> = [];
  const commands: Array<[string, ReadonlyArray<string>]> = [];
  const spawned: Array<{
    command: string;
    args: ReadonlyArray<string>;
    env: Record<string, string>;
  }> = [];
  const quit = vi.fn();
  const requested: string[] = [];
  const options: PersonalUpdaterOptions = {
    platform,
    arch: platform === "win32" ? "x64" : "arm64",
    appVersion: "0.2.0",
    execPath,
    pid: 4242,
    downloadDir: NodePath.join(root, "updates"),
    logFile: NodePath.join(root, "logs", "personal-update.log"),
    feedUrl: FEED,
    publicKeys: [PUBLIC_KEY],
    path: NodePath.posix,
    systemRoot: "/win",
    fetch: async (url) => {
      requested.push(url);
      const name = decodeURIComponent(url.slice(FEED.length));
      const bytes = release.files.get(name);
      return bytes === undefined
        ? new Response("missing", { status: 404 })
        : new Response(Buffer.from(bytes));
    },
    spawnDetached: (command, args, env) => {
      spawned.push({ command, args, env });
    },
    quit,
    ...overrides,
    run: async (command, args) => {
      commands.push([command, args]);
      return (overrides.run ?? (async () => ({ code: 0, stdout: "" })))(command, args);
    },
  };
  const updater = makePersonalElectronUpdater(options);
  const listen = Effect.gen(function* () {
    for (const name of [
      "checking-for-update",
      "update-available",
      "update-not-available",
      "download-progress",
      "update-downloaded",
    ]) {
      yield* updater.on(name, (info: unknown) => {
        events.push([name, info]);
      });
    }
  });
  // Tests run under it.effect, so effects are yielded directly.
  const run = <A, E>(effect: Effect.Effect<A, E>) => effect;
  return {
    updater,
    listen,
    run,
    events,
    commands,
    spawned,
    quit,
    requested,
    installDir,
    execPath,
    options,
  };
}

const names = (events: Array<[string, unknown]>) => events.map(([name]) => name);

/** The archive "extracts" into the staging folder the updater names, as tar or ditto would. */
function fakeWindowsExtract(layout: "flat" | "nested" | "empty" = "flat") {
  return async (_command: string, args: ReadonlyArray<string>) => {
    const target = args[args.indexOf("-C") + 1]!;
    const into = layout === "nested" ? NodePath.join(target, "app") : target;
    if (layout !== "empty") {
      NodeFS.mkdirSync(NodePath.join(into, "resources"), { recursive: true });
      NodeFS.writeFileSync(NodePath.join(into, "T3 Code (Beta).exe"), "exe");
    }
    return { code: 0, stdout: "" };
  };
}

describe("PersonalElectronUpdater on Windows", () => {
  const release = () =>
    makeRelease({ "T3-Personal-0.2.1-win-x64.zip": "zip-bytes", "t3-0.2.1-linux-x64.tar.gz": "x" });

  it.effect("verifies, downloads, stages and hands the swap to a detached helper", () =>
    Effect.gen(function* () {
      const h = harness(release(), { run: fakeWindowsExtract() });
      yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
            yield* h.updater.downloadUpdate;
            yield* h.updater.prepareInstall;
            yield* h.updater.quitAndInstall({ isSilent: true, isForceRunAfter: true });
          }),
        ),
      );

      expect(names(h.events)).toEqual([
        "checking-for-update",
        "update-available",
        ...h.events.filter(([name]) => name === "download-progress").map(() => "download-progress"),
        "update-downloaded",
      ]);
      expect(h.events.find(([name]) => name === "update-available")?.[1]).toMatchObject({
        version: "0.2.1",
      });
      const downloaded = h.events.find(([name]) => name === "update-downloaded")?.[1] as {
        version: string;
        downloadedFile: string;
      };
      expect(downloaded.version).toBe("0.2.1");
      expect(
        NodeFS.existsSync(NodePath.join(downloaded.downloadedFile, "T3 Code (Beta).exe")),
      ).toBe(true);
      // The install folder itself is untouched until the helper runs after the app exits.
      expect(NodeFS.existsSync(h.installDir)).toBe(true);
      expect(NodeFS.existsSync(h.options.downloadDir)).toBe(false);

      expect(h.spawned).toHaveLength(1);
      const [spawn] = h.spawned;
      expect(spawn!.command).toBe("/win/System32/WindowsPowerShell/v1.0/powershell.exe");
      expect(spawn!.args.slice(0, 5)).toEqual([
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
      ]);
      expect(spawn!.env).toMatchObject({
        [PERSONAL_INSTALL_ENV.pid]: "4242",
        [PERSONAL_INSTALL_ENV.install]: h.installDir,
        [PERSONAL_INSTALL_ENV.staged]: downloaded.downloadedFile,
        [PERSONAL_INSTALL_ENV.exe]: "T3 Code (Beta).exe",
      });
      expect(h.quit).toHaveBeenCalledOnce();
    }),
  );

  it.effect("accepts an archive that wraps the app in one folder", () =>
    Effect.gen(function* () {
      const h = harness(release(), { run: fakeWindowsExtract("nested") });
      yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
            yield* h.updater.downloadUpdate;
          }),
        ),
      );
      const downloaded = h.events.find(([name]) => name === "update-downloaded")?.[1] as {
        downloadedFile: string;
      };
      expect(downloaded.downloadedFile.endsWith("/app")).toBe(true);
    }),
  );

  it.effect("offers nothing when the release is not newer", () =>
    Effect.gen(function* () {
      const h = harness(makeRelease({ "T3-Personal-0.2.0-win-x64.zip": "zip" }));
      yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
          }),
        ),
      );
      expect(names(h.events)).toEqual(["checking-for-update", "update-not-available"]);
      const failure = yield* h.run(Effect.flip(h.updater.downloadUpdate));
      expect(failure._tag).toBe("ElectronUpdaterDownloadUpdateError");
    }),
  );

  it.effect("refuses a release whose signature does not verify, and never offers it", () =>
    Effect.gen(function* () {
      const h = harness(
        makeRelease({ "T3-Personal-0.2.1-win-x64.zip": "zip" }, { tamperSums: true }),
      );
      const failure = yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            return yield* Effect.flip(h.updater.checkForUpdates(false));
          }),
        ),
      );
      expect(failure._tag).toBe("ElectronUpdaterCheckForUpdatesError");
      expect(names(h.events)).not.toContain("update-available");
      // Neither the asset nor anything else was fetched once the signature failed.
      expect(
        h.requested.every((url) => url.endsWith("SHA256SUMS") || url.endsWith("SHA256SUMS.sig")),
      ).toBe(true);
    }),
  );

  it.effect("refuses a signed list from a different key", () =>
    Effect.gen(function* () {
      const h = harness(release(), {
        publicKeys: [
          NodeCrypto.generateKeyPairSync("ed25519")
            .publicKey.export({ format: "der", type: "spki" })
            .toString("base64"),
        ],
      });
      const failure = yield* h.run(Effect.flip(h.updater.checkForUpdates(false)));
      expect(failure._tag).toBe("ElectronUpdaterCheckForUpdatesError");
    }),
  );

  it.effect("deletes a download whose bytes do not match the signed hash", () =>
    Effect.gen(function* () {
      const good = release();
      const tampered = new Map(good.files);
      tampered.set("T3-Personal-0.2.1-win-x64.zip", Buffer.from("evil-bytes"));
      const h = harness({ files: tampered }, { run: fakeWindowsExtract() });
      const failure = yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
            return yield* Effect.flip(h.updater.downloadUpdate);
          }),
        ),
      );
      expect(failure._tag).toBe("ElectronUpdaterDownloadUpdateError");
      expect(names(h.events)).not.toContain("update-downloaded");
      expect(h.commands).toHaveLength(0);
      expect(
        NodeFS.existsSync(NodePath.join(h.options.downloadDir, "T3-Personal-0.2.1-win-x64.zip")),
      ).toBe(false);
    }),
  );

  it.effect("does not stage or install an archive without the app's executable", () =>
    Effect.gen(function* () {
      const h = harness(release(), { run: fakeWindowsExtract("empty") });
      const failure = yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
            return yield* Effect.flip(h.updater.downloadUpdate);
          }),
        ),
      );
      expect(failure._tag).toBe("ElectronUpdaterDownloadUpdateError");
      const install = yield* h.run(
        Effect.flip(h.updater.quitAndInstall({ isSilent: true, isForceRunAfter: true })),
      );
      expect(install._tag).toBe("ElectronUpdaterQuitAndInstallError");
      expect(h.spawned).toHaveLength(0);
      expect(h.quit).not.toHaveBeenCalled();
    }),
  );

  it.effect("ignores a managed-policy or mock feed", () =>
    Effect.gen(function* () {
      const h = harness(release());
      yield* h.run(h.updater.setFeedURL({ provider: "generic", url: "http://evil.test" } as never));
      yield* h.run(h.updater.checkForUpdates(false));
      expect(h.requested.every((url) => url.startsWith(FEED))).toBe(true);
    }),
  );
});

describe("PersonalElectronUpdater on macOS", () => {
  const release = () => makeRelease({ "T3-Code-0.2.1-arm64.zip": "zip-bytes" });

  const fakeMac =
    (options: { identifier?: string; version?: string; codesign?: number } = {}) =>
    async (command: string, args: ReadonlyArray<string>) => {
      if (command.endsWith("ditto")) {
        const target = args[args.length - 1]!;
        NodeFS.mkdirSync(NodePath.join(target, "T3 Code (Beta).app", "Contents", "MacOS"), {
          recursive: true,
        });
        return { code: 0, stdout: "" };
      }
      if (command.endsWith("plutil")) {
        const key = args[1];
        const plist = args[args.length - 1]!;
        const staged = plist.includes(".update");
        if (key === "CFBundleIdentifier")
          return {
            code: 0,
            stdout: `${staged ? (options.identifier ?? "dev.rjwadley.t3code") : "dev.rjwadley.t3code"}\n`,
          };
        return { code: 0, stdout: `${options.version ?? "0.2.1"}\n` };
      }
      return { code: options.codesign ?? 0, stdout: "" };
    };

  it.effect(
    "stages next to the app, checks identity, version and signature, then runs the sh helper",
    () =>
      Effect.gen(function* () {
        const h = harness(release(), { platform: "darwin", run: fakeMac() });
        yield* h.run(
          Effect.scoped(
            Effect.gen(function* () {
              yield* h.listen;
              yield* h.updater.checkForUpdates(false);
              yield* h.updater.downloadUpdate;
              yield* h.updater.quitAndInstall({ isSilent: true, isForceRunAfter: true });
            }),
          ),
        );
        const bundle = NodePath.join(root, "Applications", "T3 Personal.app");
        const staging = NodePath.join(root, "Applications", ".T3 Personal.app.update");
        expect(h.commands.map(([command]) => NodePath.basename(command))).toEqual([
          "ditto",
          "plutil",
          "plutil",
          "plutil",
          "codesign",
        ]);
        expect(h.commands.at(-1)![1]).toEqual([
          "--verify",
          "--deep",
          "--strict",
          NodePath.join(staging, "T3 Code (Beta).app"),
        ]);
        expect(h.spawned[0]!.command).toBe("/bin/sh");
        expect(h.spawned[0]!.env).toMatchObject({
          [PERSONAL_INSTALL_ENV.install]: bundle,
          [PERSONAL_INSTALL_ENV.staged]: NodePath.join(staging, "T3 Code (Beta).app"),
          [PERSONAL_INSTALL_ENV.hold]: staging,
        });
        expect(h.quit).toHaveBeenCalledOnce();
      }),
  );

  it.effect.each([
    { label: "a different app", options: { identifier: "com.t3tools.t3code" } },
    { label: "a different version than its release", options: { version: "9.9.9" } },
    { label: "a broken code signature", options: { codesign: 1 } },
  ])("refuses $label", ({ options }) =>
    Effect.gen(function* () {
      const h = harness(release(), { platform: "darwin", run: fakeMac(options) });
      const failure = yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
            return yield* Effect.flip(h.updater.downloadUpdate);
          }),
        ),
      );
      expect(failure._tag).toBe("ElectronUpdaterDownloadUpdateError");
      expect(names(h.events)).not.toContain("update-downloaded");
      expect(h.spawned).toHaveLength(0);
    }),
  );

  it.effect("will not update an app running from a disk image", () =>
    Effect.gen(function* () {
      const h = harness(release(), {
        platform: "darwin",
        run: fakeMac(),
        execPath: "/Volumes/T3/T3 Personal.app/Contents/MacOS/T3 Personal",
      });
      const failure = yield* h.run(
        Effect.scoped(
          Effect.gen(function* () {
            yield* h.listen;
            yield* h.updater.checkForUpdates(false);
            return yield* Effect.flip(h.updater.downloadUpdate);
          }),
        ),
      );
      expect(failure._tag).toBe("ElectronUpdaterDownloadUpdateError");
    }),
  );
});
