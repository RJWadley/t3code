/**
 * Personal update trust: nothing is installed unless the `SHA256SUMS` signature verifies, the asset
 * is named in that signed list, and the downloaded bytes match its hash.
 */
// oxlint-disable effecttsgo/node-builtin-import -- Ed25519 verification and hashing need node:crypto.
import * as NodeCrypto from "node:crypto";

import * as Schema from "effect/Schema";

import { compareSemverVersions } from "@t3tools/shared/semver";

export const PERSONAL_UPDATE_FEED_URL =
  "https://github.com/RJWadley/t3code/releases/latest/download/";
export const PERSONAL_SUMS_FILE = "SHA256SUMS";
export const PERSONAL_SUMS_SIGNATURE_FILE = "SHA256SUMS.sig";

/** Ed25519 public keys (SPKI DER, base64) whose signature on `SHA256SUMS` is accepted. */
export const PERSONAL_UPDATE_PUBLIC_KEYS: ReadonlyArray<string> = [
  "MCowBQYDK2VwAyEAGaPzIbUTuvka+srKRy/PKeP3TRZdEwkNcp2VDEzO0Rg=",
];

export type PersonalUpdatePlatform = "win32" | "darwin";

export class PersonalUpdateError extends Schema.TaggedError<PersonalUpdateError>()(
  "PersonalUpdateError",
  { reason: Schema.String },
) {
  override get message(): string {
    return this.reason;
  }
}

export const personalUpdateError = (reason: string) => new PersonalUpdateError({ reason });

/**
 * A personal build is one whose baked update feed is this fork's GitHub repository. Stock builds
 * point at pingdotgg/t3code, so they never match.
 */
export function isPersonalUpdateConfig(config: Readonly<Record<string, string>>): boolean {
  return config.provider === "github" && config.owner === "RJWadley" && config.repo === "t3code";
}

export function isPersonalUpdatePlatform(
  platform: NodeJS.Platform,
): platform is PersonalUpdatePlatform {
  return platform === "win32" || platform === "darwin";
}

const SHA256_HEX = /^[0-9a-f]{64}$/;

/** Standard `sha256sum` output: `<hex>  <name>` or `<hex> *<name>`. Anything else is rejected. */
export function parseSha256Sums(text: string): ReadonlyMap<string, string> {
  const sums = new Map<string, string>();
  for (const line of text.split(/\r?\n/)) {
    if (line.trim() === "") continue;
    const match = /^([0-9a-fA-F]{64}) [ *](.+)$/.exec(line);
    const hash = match?.[1]?.toLowerCase();
    const name = match?.[2];
    if (hash === undefined || name === undefined || !SHA256_HEX.test(hash)) {
      throw personalUpdateError("SHA256SUMS has a line that is not a SHA-256 entry.");
    }
    // A release asset name is one path segment; refuse anything that could point elsewhere.
    if (name.includes("/") || name.includes("\\") || name === "." || name === "..") {
      throw personalUpdateError("SHA256SUMS names a file outside the release.");
    }
    const previous = sums.get(name);
    if (previous !== undefined && previous !== hash) {
      throw personalUpdateError(`SHA256SUMS lists ${name} twice with different hashes.`);
    }
    sums.set(name, hash);
  }
  return sums;
}

/** True when `signature` is a valid Ed25519 signature of `data` by any trusted key. */
export function verifySumsSignature(
  data: Uint8Array,
  signature: Uint8Array,
  publicKeys: ReadonlyArray<string> = PERSONAL_UPDATE_PUBLIC_KEYS,
): boolean {
  if (signature.length !== 64) return false;
  return publicKeys.some((encoded) => {
    try {
      const key = NodeCrypto.createPublicKey({
        key: Buffer.from(encoded, "base64"),
        format: "der",
        type: "spki",
      });
      return NodeCrypto.verify(null, data, key, signature);
    } catch {
      return false;
    }
  });
}

export interface PersonalAsset {
  readonly name: string;
  readonly version: string;
  readonly sha256: string;
}

const VERSION = String.raw`(\d+\.\d+\.\d+)`;

/** The exact asset names a personal release publishes for each desktop target. */
function personalAssetPattern(platform: PersonalUpdatePlatform, arch: string): RegExp | undefined {
  if (platform === "win32" && arch === "x64") {
    return new RegExp(`^T3-Personal-${VERSION}-win-x64\\.zip$`);
  }
  if (platform === "darwin" && arch === "arm64") {
    return new RegExp(`^T3-Code-${VERSION}-arm64\\.zip$`);
  }
  return undefined;
}

/**
 * The one asset in the signed list that this machine installs. A release with several matching
 * versions is ambiguous, so it is refused instead of guessing.
 */
export function selectPersonalAsset(
  sums: ReadonlyMap<string, string>,
  platform: PersonalUpdatePlatform,
  arch: string,
): PersonalAsset {
  const pattern = personalAssetPattern(platform, arch);
  if (pattern === undefined) {
    throw personalUpdateError(`Personal releases do not include a ${platform} ${arch} build.`);
  }
  const matches: PersonalAsset[] = [];
  for (const [name, sha256] of sums) {
    const version = pattern.exec(name)?.[1];
    if (version !== undefined) matches.push({ name, version, sha256 });
  }
  const [asset, ...others] = matches;
  if (asset === undefined) {
    throw personalUpdateError(`The signed release lists no ${platform} ${arch} build.`);
  }
  if (others.length > 0) {
    throw personalUpdateError("The signed release lists more than one build for this machine.");
  }
  return asset;
}

/** Only a strictly newer stable version is offered; a feed can never move the app back. */
export function isOfferedPersonalVersion(candidate: string, running: string): boolean {
  return compareSemverVersions(candidate, running) > 0;
}

export function sha256Hex(data: Uint8Array): string {
  return NodeCrypto.createHash("sha256").update(data).digest("hex");
}

export function feedFileUrl(feedUrl: string, name: string): string {
  return new URL(encodeURIComponent(name), feedUrl.endsWith("/") ? feedUrl : `${feedUrl}/`).href;
}
