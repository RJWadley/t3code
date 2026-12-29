/**
 * Chooses the updater for this build: the personal one on a personal Windows or macOS build, stock
 * electron-updater everywhere else. Provided above the stock layer, so stock builds are unchanged.
 *
 * @module PersonalElectronUpdaterLayer
 */
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Layer from "effect/Layer";
import * as HostProcess from "@t3tools/shared/HostProcess";
import * as Electron from "electron";

import * as DesktopEnvironment from "../app/DesktopEnvironment.ts";
import * as DesktopObservability from "../app/DesktopObservability.ts";
import { isPersonalUpdateConfig, isPersonalUpdatePlatform } from "../updates/personalUpdate.ts";
import * as ElectronUpdater from "./ElectronUpdater.ts";
import {
  makePersonalElectronUpdater,
  runCommand,
  spawnDetached,
} from "./PersonalElectronUpdater.ts";

const { logInfo } = DesktopObservability.makeComponentLogger("desktop-personal-updater");

/** `resources/app-update.yml` is flat `key: value` lines. */
function parseUpdateConfig(raw: string): Record<string, string> {
  const entries: Record<string, string> = {};
  for (const line of raw.split("\n")) {
    const match = line.match(/^(\w+):\s*(.+)$/);
    if (match?.[1] && match[2]) entries[match[1]] = match[2].trim();
  }
  return entries;
}

export const layer = Layer.effect(
  ElectronUpdater.ElectronUpdater,
  Effect.gen(function* () {
    const stock = yield* ElectronUpdater.ElectronUpdater;
    const environment = yield* DesktopEnvironment.DesktopEnvironment;
    const fileSystem = yield* FileSystem.FileSystem;
    const context = yield* Effect.context<never>();
    const hostEnvironment = yield* HostProcess.Environment;

    if (!isPersonalUpdatePlatform(environment.platform) || !environment.isPackaged) return stock;
    const raw = yield* fileSystem
      .readFileString(environment.appUpdateYmlPath, "utf-8")
      .pipe(Effect.orElseSucceed(() => ""));
    if (!isPersonalUpdateConfig(parseUpdateConfig(raw))) return stock;

    yield* logInfo("using the personal update channel", { platform: environment.platform });
    return makePersonalElectronUpdater({
      platform: environment.platform,
      arch: environment.processArch,
      appVersion: environment.appVersion,
      execPath: process.execPath,
      pid: process.pid,
      downloadDir: environment.path.join(environment.baseDir, "updates", "personal"),
      logFile: environment.path.join(environment.logDir, "personal-update.log"),
      systemRoot: hostEnvironment.SystemRoot,
      fetch: (url, init) => Electron.net.fetch(url, init),
      run: runCommand,
      spawnDetached,
      quit: () => Electron.app.quit(),
      log: (message, fields) => {
        void Effect.runPromiseWith(context)(logInfo(message, fields));
      },
    });
  }),
);
