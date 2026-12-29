// oxlint-disable effecttsgo/node-builtin-import -- Generates real Ed25519 keys to exercise signature checks.
import * as NodeCrypto from "node:crypto";
import { describe, expect, it } from "vite-plus/test";

import {
  PERSONAL_UPDATE_PUBLIC_KEYS,
  PersonalUpdateError,
  feedFileUrl,
  isOfferedPersonalVersion,
  isPersonalUpdateConfig,
  parseSha256Sums,
  selectPersonalAsset,
  sha256Hex,
  verifySumsSignature,
} from "./personalUpdate.ts";

const HASH_A = "a".repeat(64);
const HASH_B = "b".repeat(64);

function keyPair() {
  const { publicKey, privateKey } = NodeCrypto.generateKeyPairSync("ed25519");
  return {
    privateKey,
    publicKey: publicKey.export({ format: "der", type: "spki" }).toString("base64"),
  };
}

describe("personal update config", () => {
  it("recognises only this fork's GitHub feed", () => {
    expect(isPersonalUpdateConfig({ provider: "github", owner: "RJWadley", repo: "t3code" })).toBe(
      true,
    );
    expect(isPersonalUpdateConfig({ provider: "github", owner: "pingdotgg", repo: "t3code" })).toBe(
      false,
    );
    expect(isPersonalUpdateConfig({ provider: "generic", owner: "RJWadley", repo: "t3code" })).toBe(
      false,
    );
    expect(isPersonalUpdateConfig({})).toBe(false);
  });

  it("ships the signing key the release is signed with", () => {
    const key = NodeCrypto.createPublicKey({
      key: Buffer.from(PERSONAL_UPDATE_PUBLIC_KEYS[0]!, "base64"),
      format: "der",
      type: "spki",
    });
    expect(key.asymmetricKeyType).toBe("ed25519");
  });
});

describe("parseSha256Sums", () => {
  it("reads sha256sum output in text and binary mode", () => {
    const sums = parseSha256Sums(`${HASH_A}  a.zip\n${HASH_B.toUpperCase()} *b.zip\n\n`);
    expect(sums.get("a.zip")).toBe(HASH_A);
    expect(sums.get("b.zip")).toBe(HASH_B);
  });

  it("rejects malformed lines, path-like names and conflicting duplicates", () => {
    expect(() => parseSha256Sums("not a hash  a.zip")).toThrow(PersonalUpdateError);
    expect(() => parseSha256Sums(`${HASH_A}  ../a.zip`)).toThrow(PersonalUpdateError);
    expect(() => parseSha256Sums(`${HASH_A}  dir/a.zip`)).toThrow(PersonalUpdateError);
    expect(() => parseSha256Sums(`${HASH_A}  a.zip\n${HASH_B}  a.zip`)).toThrow(
      PersonalUpdateError,
    );
  });
});

describe("verifySumsSignature", () => {
  const { privateKey, publicKey } = keyPair();
  const data = Buffer.from(`${HASH_A}  a.zip\n`);
  const signature = NodeCrypto.sign(null, data, privateKey);

  it("accepts the trusted key's signature over the exact bytes", () => {
    expect(verifySumsSignature(data, signature, [publicKey])).toBe(true);
  });

  it("rejects changed bytes, another key, a bad length and an unusable key", () => {
    expect(verifySumsSignature(Buffer.from(`${HASH_B}  a.zip\n`), signature, [publicKey])).toBe(
      false,
    );
    expect(verifySumsSignature(data, signature, [keyPair().publicKey])).toBe(false);
    expect(verifySumsSignature(data, signature.subarray(1), [publicKey])).toBe(false);
    expect(verifySumsSignature(data, signature, ["not a key"])).toBe(false);
    expect(verifySumsSignature(data, signature, [])).toBe(false);
  });

  it("accepts any key in the list, so a key can be rotated", () => {
    expect(verifySumsSignature(data, signature, [keyPair().publicKey, publicKey])).toBe(true);
  });
});

describe("selectPersonalAsset", () => {
  const sums = new Map([
    ["T3-Personal-0.2.4-win-x64.zip", HASH_A],
    ["T3-Code-0.2.4-arm64.zip", HASH_B],
    ["T3-Code-0.2.4-arm64.dmg", HASH_B],
    ["t3-0.2.4-linux-x64.tar.gz", HASH_B],
  ]);

  it("picks the exact Windows and macOS assets", () => {
    expect(selectPersonalAsset(sums, "win32", "x64")).toEqual({
      name: "T3-Personal-0.2.4-win-x64.zip",
      version: "0.2.4",
      sha256: HASH_A,
    });
    expect(selectPersonalAsset(sums, "darwin", "arm64")).toMatchObject({
      name: "T3-Code-0.2.4-arm64.zip",
      version: "0.2.4",
    });
  });

  it("refuses an unsupported architecture, a missing asset and an ambiguous release", () => {
    expect(() => selectPersonalAsset(sums, "win32", "arm64")).toThrow(PersonalUpdateError);
    expect(() => selectPersonalAsset(sums, "darwin", "x64")).toThrow(PersonalUpdateError);
    expect(() =>
      selectPersonalAsset(new Map([["t3-0.2.4-linux-x64.tar.gz", HASH_A]]), "win32", "x64"),
    ).toThrow(PersonalUpdateError);
    expect(() =>
      selectPersonalAsset(
        new Map([
          ["T3-Personal-0.2.4-win-x64.zip", HASH_A],
          ["T3-Personal-0.2.5-win-x64.zip", HASH_B],
        ]),
        "win32",
        "x64",
      ),
    ).toThrow(PersonalUpdateError);
  });

  it("does not match look-alike names", () => {
    for (const name of [
      "T3-Personal-0.2.4-win-x64.zip.exe",
      "x-T3-Personal-0.2.4-win-x64.zip",
      "T3-Personal-0.2.4-nightly.1-win-x64.zip",
      "T3-Personal-0.2-win-x64.zip",
    ]) {
      expect(() => selectPersonalAsset(new Map([[name, HASH_A]]), "win32", "x64")).toThrow(
        PersonalUpdateError,
      );
    }
  });
});

describe("version and url helpers", () => {
  it("offers only strictly newer versions", () => {
    expect(isOfferedPersonalVersion("0.2.1", "0.2.0")).toBe(true);
    expect(isOfferedPersonalVersion("0.2.0", "0.2.0")).toBe(false);
    expect(isOfferedPersonalVersion("0.1.9", "0.2.0")).toBe(false);
    expect(isOfferedPersonalVersion("0.2.0", "0.2.0-nightly.20261229.1")).toBe(true);
  });

  it("builds feed file urls and hashes bytes", () => {
    expect(feedFileUrl("https://example.com/releases/latest/download/", "SHA256SUMS")).toBe(
      "https://example.com/releases/latest/download/SHA256SUMS",
    );
    expect(feedFileUrl("https://example.com/feed", "a b.zip")).toBe(
      "https://example.com/feed/a%20b.zip",
    );
    expect(sha256Hex(Buffer.from("abc"))).toBe(
      "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    );
  });
});
