import { requireOptionalNativeModule } from "expo";

/** The package the personal build installs as. The native side enforces the same gate. */
export const PERSONAL_APK_PACKAGE = "dev.rjwadley.t3code";

export const PERSONAL_APK_URL =
  "https://github.com/RJWadley/t3code/releases/latest/download/t3-personal.apk";

/** "prompted" means Android opened the confirmation dialog. Only the user can approve installation. */
export type PersonalApkInstallResult = "prompted" | "current" | "unavailable" | "permission";

interface PersonalApkNativeModule {
  readonly isPersonalApk: () => boolean;
  readonly install: (url: string) => Promise<string>;
}

// Optional so stale dev clients and iOS never throw at import time.
const nativeModule = requireOptionalNativeModule<PersonalApkNativeModule>("T3PersonalApk");

let installInFlight: Promise<PersonalApkInstallResult> | null = null;

export function isPersonalApk(): boolean {
  try {
    return nativeModule?.isPersonalApk() === true;
  } catch {
    return false;
  }
}

function parseResult(value: unknown): PersonalApkInstallResult {
  return value === "prompted" || value === "current" || value === "permission"
    ? value
    : "unavailable";
}

/**
 * Downloads the latest personal APK, verifies it is this app (same package, same signing
 * certificates, higher versionCode) and opens the system install confirmation. Call only from an
 * explicit user action: it fetches the APK and may open system settings.
 */
export function installPersonalApk(): Promise<PersonalApkInstallResult> {
  if (!nativeModule || !isPersonalApk()) return Promise.resolve("unavailable");
  installInFlight ??= nativeModule
    .install(PERSONAL_APK_URL)
    .then(parseResult, () => "unavailable" as const)
    .finally(() => {
      installInFlight = null;
    });
  return installInFlight;
}
