/**
 * The `ElectronUpdater` service for personal builds: it swaps a staged folder (Windows) or app
 * bundle (macOS) in place. What is trusted is decided in `personalUpdate.ts`.
 */
// oxlint-disable effecttsgo/node-builtin-import -- Streams a download to disk, extracts it with the OS archiver and hands the swap to a detached helper.
import * as NodeChildProcess from "node:child_process";
import * as NodeCrypto from "node:crypto";
import * as NodeFS from "node:fs";
import * as NodePath from "node:path";

import * as Effect from "effect/Effect";

import * as ElectronUpdater from "./ElectronUpdater.ts";
import {
  PERSONAL_SUMS_FILE,
  PERSONAL_SUMS_SIGNATURE_FILE,
  PERSONAL_UPDATE_FEED_URL,
  PERSONAL_UPDATE_PUBLIC_KEYS,
  personalUpdateError,
  feedFileUrl,
  isOfferedPersonalVersion,
  parseSha256Sums,
  selectPersonalAsset,
  verifySumsSignature,
  type PersonalAsset,
  type PersonalUpdatePlatform,
} from "../updates/personalUpdate.ts";
import {
  MAC_SWAP_SCRIPT,
  PERSONAL_INSTALL_ENV,
  WINDOWS_SWAP_SCRIPT,
} from "../updates/personalInstallScripts.ts";

const MAX_SUMS_BYTES = 1 << 20;
const SIGNATURE_BYTES = 64;

interface CommandResult {
  readonly code: number;
  readonly stdout: string;
}

export interface PersonalUpdaterOptions {
  readonly platform: PersonalUpdatePlatform;
  readonly arch: string;
  readonly appVersion: string;
  /** The running executable: `...\T3 Code (Beta).exe`, or `.../T3 Personal.app/Contents/MacOS/...`. */
  readonly execPath: string;
  readonly pid: number;
  /** Where downloads are kept until they are staged. */
  readonly downloadDir: string;
  readonly logFile: string;
  readonly feedUrl?: string | undefined;
  readonly publicKeys?: ReadonlyArray<string> | undefined;
  /** Windows system folder, for the built-in `tar.exe` and PowerShell. */
  readonly systemRoot?: string | undefined;
  readonly path?: NodePath.PlatformPath | undefined;
  readonly fetch: (url: string, init: { readonly signal: AbortSignal }) => Promise<Response>;
  readonly run: (command: string, args: ReadonlyArray<string>) => Promise<CommandResult>;
  readonly spawnDetached: (
    command: string,
    args: ReadonlyArray<string>,
    env: Readonly<Record<string, string>>,
  ) => void;
  readonly quit: () => void;
  readonly log?: (message: string, fields?: Record<string, unknown>) => void;
}

interface StagedUpdate {
  readonly version: string;
  readonly installPath: string;
  readonly stagedPath: string;
  readonly stagingRoot: string;
}

type Listener = (...args: Array<unknown>) => void;

export function makePersonalElectronUpdater(
  options: PersonalUpdaterOptions,
): ElectronUpdater.ElectronUpdater["Service"] {
  const path = options.path ?? (options.platform === "win32" ? NodePath.win32 : NodePath.posix);
  const feedUrl = options.feedUrl ?? PERSONAL_UPDATE_FEED_URL;
  const publicKeys = options.publicKeys ?? PERSONAL_UPDATE_PUBLIC_KEYS;
  const log = options.log ?? (() => undefined);
  const listeners = new Map<string, Set<Listener>>();
  let channel = "latest";
  let allowDowngrade = false;
  let offer: PersonalAsset | undefined;
  let staged: StagedUpdate | undefined;

  const emit = (eventName: string, ...args: Array<unknown>) => {
    for (const listener of listeners.get(eventName) ?? []) listener(...args);
  };

  const fetchBytes = async (name: string, limit: number, signal: AbortSignal) => {
    const response = await options.fetch(feedFileUrl(feedUrl, name), { signal });
    if (!response.ok)
      throw personalUpdateError(`${name} could not be fetched (${response.status}).`);
    const bytes = new Uint8Array(await response.arrayBuffer());
    if (bytes.length > limit) throw personalUpdateError(`${name} is larger than expected.`);
    return bytes;
  };

  /** Fetches the release's signed hash list, and fails closed unless its signature verifies. */
  const readSignedSums = async (signal: AbortSignal) => {
    const [sumsBytes, signature] = await Promise.all([
      fetchBytes(PERSONAL_SUMS_FILE, MAX_SUMS_BYTES, signal),
      fetchBytes(PERSONAL_SUMS_SIGNATURE_FILE, SIGNATURE_BYTES, signal),
    ]);
    if (!verifySumsSignature(sumsBytes, signature, publicKeys)) {
      throw personalUpdateError("The release's SHA256SUMS signature did not verify.");
    }
    return parseSha256Sums(new TextDecoder("utf-8", { fatal: true }).decode(sumsBytes));
  };

  const check = async (signal: AbortSignal) => {
    emit("checking-for-update");
    const sums = await readSignedSums(signal);
    const asset = selectPersonalAsset(sums, options.platform, options.arch);
    if (!isOfferedPersonalVersion(asset.version, options.appVersion)) {
      offer = undefined;
      emit("update-not-available", { version: options.appVersion });
      return;
    }
    offer = asset;
    emit("update-available", { version: asset.version });
  };

  const downloadVerified = async (
    asset: PersonalAsset,
    destination: string,
    signal: AbortSignal,
  ) => {
    const response = await options.fetch(feedFileUrl(feedUrl, asset.name), { signal });
    if (!response.ok || response.body === null) {
      throw personalUpdateError(`${asset.name} could not be downloaded (${response.status}).`);
    }
    const total = Number(response.headers.get("content-length") ?? "0");
    const hash = NodeCrypto.createHash("sha256");
    const file = await NodeFS.promises.open(destination, "w");
    let received = 0;
    let lastPercent = -1;
    try {
      const reader = response.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        hash.update(value);
        await file.write(value);
        received += value.length;
        const percent = total > 0 ? Math.min(100, Math.floor((received / total) * 100)) : 0;
        if (percent !== lastPercent) {
          lastPercent = percent;
          emit("download-progress", { percent });
        }
      }
    } finally {
      await file.close();
    }
    if (hash.digest("hex") !== asset.sha256) {
      await NodeFS.promises.rm(destination, { force: true });
      throw personalUpdateError(
        `${asset.name} does not match its signed SHA-256. The release may have changed during the download; it will be retried.`,
      );
    }
    emit("download-progress", { percent: 100 });
  };

  const resetDirectory = async (directory: string) => {
    await NodeFS.promises.rm(directory, { recursive: true, force: true });
    await NodeFS.promises.mkdir(directory, { recursive: true });
  };

  const exists = (target: string) =>
    NodeFS.promises.access(target).then(
      () => true,
      () => false,
    );

  const stageWindows = async (archive: string, version: string): Promise<StagedUpdate> => {
    const installPath = path.dirname(options.execPath);
    const executable = path.basename(options.execPath);
    const stagingRoot = `${installPath}.update`;
    await resetDirectory(stagingRoot);
    const tar = path.join(options.systemRoot ?? "C:\\Windows", "System32", "tar.exe");
    const extracted = await options.run(tar, ["-xf", archive, "-C", stagingRoot]);
    if (extracted.code !== 0)
      throw personalUpdateError("The update archive could not be extracted.");

    let payload = stagingRoot;
    if (!(await exists(path.join(payload, executable)))) {
      const entries = await NodeFS.promises.readdir(stagingRoot, { withFileTypes: true });
      const folders = entries.filter((entry) => entry.isDirectory());
      const only = folders.length === 1 && entries.length === 1 ? folders[0] : undefined;
      if (only === undefined) throw personalUpdateError(`The update has no ${executable}.`);
      payload = path.join(stagingRoot, only.name);
    }
    if (
      !(await exists(path.join(payload, executable))) ||
      !(await exists(path.join(payload, "resources")))
    ) {
      throw personalUpdateError(`The update has no ${executable} with its resources.`);
    }
    return { version, installPath, stagedPath: payload, stagingRoot };
  };

  const plistValue = async (bundle: string, key: string) => {
    const result = await options.run("/usr/bin/plutil", [
      "-extract",
      key,
      "raw",
      "-o",
      "-",
      path.join(bundle, "Contents", "Info.plist"),
    ]);
    if (result.code !== 0) throw personalUpdateError(`The app bundle has no ${key}.`);
    return result.stdout.trim();
  };

  const stageMac = async (archive: string, version: string): Promise<StagedUpdate> => {
    const match = /^(.*\.app)\/Contents\/MacOS\/[^/]+$/.exec(options.execPath);
    const installPath = match?.[1];
    if (installPath === undefined)
      throw personalUpdateError("The app is not running from an app bundle.");
    if (installPath.startsWith("/Volumes/") || installPath.includes("/AppTranslocation/")) {
      throw personalUpdateError(
        "Move the app out of the disk image or quarantine, then reopen it.",
      );
    }
    const stagingRoot = path.join(
      path.dirname(installPath),
      `.${path.basename(installPath)}.update`,
    );
    await resetDirectory(stagingRoot);
    const extracted = await options.run("/usr/bin/ditto", ["-x", "-k", archive, stagingRoot]);
    if (extracted.code !== 0)
      throw personalUpdateError("The update archive could not be extracted.");

    const apps = (await NodeFS.promises.readdir(stagingRoot, { withFileTypes: true })).filter(
      (entry) => entry.isDirectory() && entry.name.endsWith(".app"),
    );
    const [app, ...others] = apps;
    if (app === undefined || others.length > 0) {
      throw personalUpdateError("The update must contain exactly one app bundle.");
    }
    const stagedPath = path.join(stagingRoot, app.name);
    const [stagedId, currentId, stagedVersion] = await Promise.all([
      plistValue(stagedPath, "CFBundleIdentifier"),
      plistValue(installPath, "CFBundleIdentifier"),
      plistValue(stagedPath, "CFBundleShortVersionString"),
    ]);
    if (stagedId !== currentId) throw personalUpdateError("The update is a different app.");
    if (stagedVersion !== version)
      throw personalUpdateError("The update's version does not match its release.");
    // An ad hoc signature carries no identity, but it still seals every file in the bundle.
    const signature = await options.run("/usr/bin/codesign", [
      "--verify",
      "--deep",
      "--strict",
      stagedPath,
    ]);
    if (signature.code !== 0)
      throw personalUpdateError("The update's code signature is not intact.");
    return { version, installPath, stagedPath, stagingRoot };
  };

  const download = async (signal: AbortSignal) => {
    const asset = offer;
    if (asset === undefined) throw personalUpdateError("There is no update to download.");
    await resetDirectory(options.downloadDir);
    const archive = path.join(options.downloadDir, asset.name);
    await downloadVerified(asset, archive, signal);
    staged = undefined;
    const next =
      options.platform === "win32"
        ? await stageWindows(archive, asset.version)
        : await stageMac(archive, asset.version);
    await NodeFS.promises.rm(options.downloadDir, { recursive: true, force: true });
    staged = next;
    emit("update-downloaded", { version: asset.version, downloadedFile: next.stagedPath });
  };

  const install = async () => {
    const update = staged;
    if (update === undefined || !(await exists(update.stagedPath))) {
      throw personalUpdateError("The staged update is gone.");
    }
    const env = {
      [PERSONAL_INSTALL_ENV.pid]: String(options.pid),
      [PERSONAL_INSTALL_ENV.install]: update.installPath,
      [PERSONAL_INSTALL_ENV.staged]: update.stagedPath,
      [PERSONAL_INSTALL_ENV.hold]: update.stagingRoot,
      [PERSONAL_INSTALL_ENV.log]: options.logFile,
      ...(options.platform === "win32"
        ? { [PERSONAL_INSTALL_ENV.exe]: path.basename(options.execPath) }
        : {}),
    };
    await NodeFS.promises.mkdir(path.dirname(options.logFile), { recursive: true });
    if (options.platform === "win32") {
      const powershell = path.join(
        options.systemRoot ?? "C:\\Windows",
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
      );
      options.spawnDetached(
        powershell,
        [
          "-NoProfile",
          "-NonInteractive",
          "-WindowStyle",
          "Hidden",
          "-Command",
          WINDOWS_SWAP_SCRIPT,
        ],
        env,
      );
    } else {
      options.spawnDetached("/bin/sh", ["-c", MAC_SWAP_SCRIPT], env);
    }
    log("handed the install to the swap helper", { version: update.version });
    options.quit();
  };

  const checkError = (cause: unknown) =>
    new ElectronUpdater.ElectronUpdaterCheckForUpdatesError({ channel, cause });
  const installError = (cause: unknown) =>
    new ElectronUpdater.ElectronUpdaterQuitAndInstallError({
      channel,
      isSilent: true,
      isForceRunAfter: true,
      cause,
    });

  const fn = (name: string) => `PersonalElectronUpdater.${name}`;
  return ElectronUpdater.ElectronUpdater.of({
    // The feed is fixed: a managed-policy mirror or the mock server must not redirect trust.
    setFeedURL: Effect.fn(fn("setFeedURL"))(() => Effect.void),
    setAutoDownload: Effect.fn(fn("setAutoDownload"))(() => Effect.void),
    setAutoInstallOnAppQuit: Effect.fn(fn("setAutoInstallOnAppQuit"))(() => Effect.void),
    setChannel: Effect.fn(fn("setChannel"))((value: string) =>
      Effect.sync(() => {
        channel = value;
      }),
    ),
    setAllowPrerelease: Effect.fn(fn("setAllowPrerelease"))(() => Effect.void),
    allowDowngrade: Effect.sync(() => allowDowngrade),
    // Stored so callers can restore it, but a personal build never installs an older version.
    setAllowDowngrade: Effect.fn(fn("setAllowDowngrade"))((value: boolean) =>
      Effect.sync(() => {
        allowDowngrade = value;
      }),
    ),
    setFullChangelog: Effect.fn(fn("setFullChangelog"))(() => Effect.void),
    setDisableDifferentialDownload: Effect.fn(fn("setDisableDifferentialDownload"))(
      () => Effect.void,
    ),
    checkForUpdates: Effect.fn(fn("checkForUpdates"))(() =>
      Effect.tryPromise({ try: (signal) => check(signal), catch: checkError }),
    ),
    downloadUpdate: Effect.tryPromise({
      try: (signal) => download(signal),
      catch: (cause) => new ElectronUpdater.ElectronUpdaterDownloadUpdateError({ channel, cause }),
    }),
    prepareInstall: Effect.void,
    quitAndInstall: Effect.fn(fn("quitAndInstall"))(() =>
      Effect.tryPromise({ try: install, catch: installError }),
    ),
    on: Effect.fn(fn("on"))(
      <Args extends ReadonlyArray<unknown>>(eventName: string, listener: (...args: Args) => void) =>
        Effect.acquireRelease(
          Effect.sync(() => {
            const set = listeners.get(eventName) ?? new Set<Listener>();
            set.add(listener as unknown as Listener);
            listeners.set(eventName, set);
          }),
          () =>
            Effect.sync(() => {
              listeners.get(eventName)?.delete(listener as unknown as Listener);
            }),
        ).pipe(Effect.asVoid),
    ),
  });
}

export const runCommand = (command: string, args: ReadonlyArray<string>): Promise<CommandResult> =>
  new Promise((resolve, reject) => {
    NodeChildProcess.execFile(
      command,
      [...args],
      { windowsHide: true, maxBuffer: 1 << 20 },
      (error, stdout) => {
        if (error === null) return resolve({ code: 0, stdout });
        const code = (error as { code?: unknown }).code;
        if (typeof code === "number") return resolve({ code, stdout });
        reject(error);
      },
    );
  });

export const spawnDetached = (
  command: string,
  args: ReadonlyArray<string>,
  env: Readonly<Record<string, string>>,
): void => {
  const child = NodeChildProcess.spawn(command, [...args], {
    detached: true,
    stdio: "ignore",
    windowsHide: true,
    env: { ...process.env, ...env },
  });
  child.unref();
};
