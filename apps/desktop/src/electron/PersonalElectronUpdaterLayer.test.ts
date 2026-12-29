import * as NodePath from "@effect/platform-node/NodePath";
import { assert, describe, it } from "@effect/vitest";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Layer from "effect/Layer";
import * as Path from "effect/Path";

import * as DesktopEnvironment from "../app/DesktopEnvironment.ts";
import * as ElectronUpdater from "./ElectronUpdater.ts";
import * as PersonalElectronUpdaterLayer from "./PersonalElectronUpdaterLayer.ts";

const PERSONAL_YML = "provider: github\nowner: RJWadley\nrepo: t3code\nreleaseType: release\n";
const STOCK_YML = "provider: github\nowner: pingdotgg\nrepo: t3code\nreleaseType: release\n";

// Only the stock service's identity matters here, so it is a distinct marker object.
const stock = { stock: true } as unknown as ElectronUpdater.ElectronUpdater["Service"];

const resolve = (options: {
  readonly platform: NodeJS.Platform;
  readonly yml: string | undefined;
  readonly isPackaged?: boolean;
}) =>
  Effect.gen(function* () {
    const path = yield* Path.Path;
    return yield* Effect.service(ElectronUpdater.ElectronUpdater).pipe(
      Effect.provide(
        PersonalElectronUpdaterLayer.layer.pipe(
          Layer.provide(
            Layer.mergeAll(
              Layer.succeed(ElectronUpdater.ElectronUpdater, stock),
              Layer.succeed(DesktopEnvironment.DesktopEnvironment, {
                path,
                platform: options.platform,
                processArch: "x64",
                isPackaged: options.isPackaged ?? true,
                appVersion: "0.2.0",
                appUpdateYmlPath: "/app/resources/app-update.yml",
                baseDir: "/home/.t3",
                logDir: "/home/.t3/logs",
              } as unknown as DesktopEnvironment.DesktopEnvironment["Service"]),
              Layer.succeed(
                FileSystem.FileSystem,
                FileSystem.makeNoop({
                  readFileString: () =>
                    options.yml === undefined
                      ? Effect.fail(new Error("ENOENT") as never)
                      : Effect.succeed(options.yml),
                }),
              ),
            ),
          ),
        ),
      ),
    );
  }).pipe(Effect.provide(NodePath.layer));

describe("PersonalElectronUpdaterLayer", () => {
  it.effect("uses the personal updater for a personal Windows or macOS build", () =>
    Effect.gen(function* () {
      for (const platform of ["win32", "darwin"] as const) {
        const updater = yield* resolve({ platform, yml: PERSONAL_YML });
        assert.notStrictEqual(updater, stock);
      }
    }),
  );

  it.effect(
    "keeps stock electron-updater for stock builds, Linux, dev runs and a missing feed",
    () =>
      Effect.gen(function* () {
        assert.strictEqual(yield* resolve({ platform: "win32", yml: STOCK_YML }), stock);
        assert.strictEqual(yield* resolve({ platform: "darwin", yml: undefined }), stock);
        assert.strictEqual(yield* resolve({ platform: "linux", yml: PERSONAL_YML }), stock);
        assert.strictEqual(
          yield* resolve({ platform: "win32", yml: PERSONAL_YML, isPackaged: false }),
          stock,
        );
      }),
  );
});
