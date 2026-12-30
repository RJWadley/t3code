import { requireOptionalNativeModule } from "expo";

/** The package the personal build installs as. The native side enforces the same gate. */
export const PERSONAL_APK_PACKAGE = "dev.rjwadley.t3code";

/**
 * "prompted" means Android opened the confirmation dialog. Only the user can approve installation.
 * "missing" is a link the server no longer honors (expired, or the app is gone from its feed), and
 * "mismatch" an APK that is not this app, signed by the same certificates, with a higher versionCode.
 */
export type PersonalApkInstallResult =
  | "prompted"
  | "current"
  | "unavailable"
  | "permission"
  | "missing"
  | "mismatch";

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
  return value === "prompted" ||
    value === "current" ||
    value === "permission" ||
    value === "missing" ||
    value === "mismatch"
    ? value
    : "unavailable";
}

/**
 * Downloads the APK behind `url`, verifies it is this app (same package, same signing
 * certificates, higher versionCode) and opens the system install confirmation. `url` is a server's
 * signed, short-lived link: never log or store it. Call only from an explicit user action: it
 * fetches the APK and may open system settings.
 */
export function installPersonalApk(url: string): Promise<PersonalApkInstallResult> {
  if (!nativeModule || !isPersonalApk()) return Promise.resolve("unavailable");
  installInFlight ??= nativeModule
    .install(url)
    .then(parseResult, () => "unavailable" as const)
    .finally(() => {
      installInFlight = null;
    });
  return installInFlight;
}
