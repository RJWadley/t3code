// Verifies the personal feed's signed source for the Mac build fallback (mirrors sign_release.py).
// `latest <dir>` checks SHA256SUMS/.sig and source.txt; `verify <dir> <version>` also rebase.patch.
// Prints version=, fork=, upstream= and tree= lines; exits non-zero on any mismatch.
import * as NodeCrypto from "node:crypto";
import * as NodeFS from "node:fs";
import * as NodePath from "node:path";
import * as NodeURL from "node:url";

// Same key as PUBLIC in sign_release.py (base64 SPKI DER).
export const PUBLIC = "MCowBQYDK2VwAyEAGaPzIbUTuvka+srKRy/PKeP3TRZdEwkNcp2VDEzO0Rg=";

export function parseManifest(text) {
  const hashes = new Map();
  if (!text.endsWith("\n")) throw new Error("Invalid build manifest");
  for (const line of text.slice(0, -1).split("\n")) {
    const match = /^([0-9a-f]{64}) {2}([a-zA-Z0-9][a-zA-Z0-9_.+-]*)$/.exec(line);
    if (!match || hashes.has(match[2])) throw new Error("Invalid build manifest");
    hashes.set(match[2], match[1]);
  }
  for (const name of ["source.txt", "rebase.patch"]) {
    if (!hashes.has(name)) throw new Error(`Manifest does not list ${name}`);
  }
  return hashes;
}

export function verifySignature(manifest, signature, publicKeyBase64 = PUBLIC) {
  const key = NodeCrypto.createPublicKey({
    key: Buffer.from(publicKeyBase64, "base64"),
    format: "der",
    type: "spki",
  });
  if (signature.length !== 64) throw new Error("Bad signature length");
  if (!NodeCrypto.verify(null, manifest, key, signature)) {
    throw new Error("SHA256SUMS signature is invalid");
  }
}

export function parseSource(text) {
  const match =
    /^Fork ([0-9a-f]{40})\nUpstream ([0-9a-f]{40})\nTree ([0-9a-f]{40})\nVersion (0\.2\.[1-9][0-9]*)\n$/.exec(
      text,
    );
  if (!match) throw new Error("Unrecognized source.txt");
  return { fork: match[1], upstream: match[2], tree: match[3], version: match[4] };
}

const sha256 = (buffer) => NodeCrypto.createHash("sha256").update(buffer).digest("hex");

function checkedFiles(dir, names, publicKeyBase64) {
  const manifest = NodeFS.readFileSync(NodePath.join(dir, "SHA256SUMS"));
  const signature = NodeFS.readFileSync(NodePath.join(dir, "SHA256SUMS.sig"));
  verifySignature(manifest, signature, publicKeyBase64);
  const hashes = parseManifest(manifest.toString("utf8"));
  for (const name of names) {
    if (sha256(NodeFS.readFileSync(NodePath.join(dir, name))) !== hashes.get(name)) {
      throw new Error(`${name} does not match the signed manifest`);
    }
  }
  return parseSource(NodeFS.readFileSync(NodePath.join(dir, "source.txt"), "utf8"));
}

export function verifyLatest(dir, publicKeyBase64 = PUBLIC) {
  return checkedFiles(dir, ["source.txt"], publicKeyBase64);
}

export function verifyVersion(dir, version, publicKeyBase64 = PUBLIC) {
  const source = checkedFiles(dir, ["source.txt", "rebase.patch"], publicKeyBase64);
  if (source.version !== version) {
    throw new Error(`Signed source is version ${source.version}, expected ${version}`);
  }
  return source;
}

function print({ version, fork, upstream, tree }) {
  console.log(`version=${version}\nfork=${fork}\nupstream=${upstream}\ntree=${tree}`);
}

function main(argv) {
  const [command, dir, version] = argv;
  // Only a test run may substitute the key.
  const key =
    (process.env.T3_FALLBACK_TEST === "1" && process.env.T3_FALLBACK_PUBLIC_KEY) || PUBLIC;
  if (command === "latest" && dir) print(verifyLatest(dir, key));
  else if (command === "verify" && dir && version) print(verifyVersion(dir, version, key));
  else throw new Error("usage: verify_release.mjs latest <dir> | verify <dir> <version>");
}

if (process.argv[1] && import.meta.url === NodeURL.pathToFileURL(process.argv[1]).href) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(`verify_release: ${error.message}`);
    process.exit(1);
  }
}
