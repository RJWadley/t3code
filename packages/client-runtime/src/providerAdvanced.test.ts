import { EnvironmentId } from "@t3tools/contracts/baseSchemas";
import { ProviderDriverKind, ProviderInstanceId } from "@t3tools/contracts/providerInstance";
import { DEFAULT_SERVER_SETTINGS } from "@t3tools/contracts/settings";
import { describe, expect, it } from "vite-plus/test";

import { idleCompactionOptions, idleCompactionTargets } from "./providerAdvanced.ts";
import type { ProvidersEnvironment } from "./providersMatrix.ts";

describe("idle compaction setting", () => {
  it("offers every mode, including before the cache expires, when only Antigravity is configured", () => {
    const antigravity = ProviderInstanceId.make("antigravity");
    const environment = {
      environmentId: EnvironmentId.make("local"),
      label: "local",
      machine: "server",
      online: true,
      canManage: true,
      canWriteSettings: true,
      config: {
        settings: {
          ...DEFAULT_SERVER_SETTINGS,
          // A current server reports the mode; only a server from before modes lacks "Never".
          idleCompaction: "onReturn",
          providerInstances: {
            [antigravity]: { driver: ProviderDriverKind.make("antigravity"), enabled: true },
          },
        },
      },
      providers: [],
    } as unknown as ProvidersEnvironment;

    expect(idleCompactionOptions([environment])).toEqual(["onReturn", "beforeCacheExpires", "off"]);
    expect(idleCompactionTargets([environment]).map(({ blocked }) => blocked)).toEqual([null]);
  });
});
