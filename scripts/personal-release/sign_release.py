"""Sign personal T3 releases locally. Never execute code from a downloaded build."""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

REPO = "RJWadley/t3code"
WORKFLOW = ".github/workflows/personal-release.yml"
STATE = Path.home() / ".local/state/t3-personal-android"
TOOLS = Path.home() / ".cache/t3-personal-android/tools"
BUILD = TOOLS / "sdk/build-tools/37.0.0"
CERT = "c2d120fe0747aab0f4d93a3554dfad0424699bc5771eb09ea4da0990a307e430"
PUBLIC = "MCowBQYDK2VwAyEAGaPzIbUTuvka+srKRy/PKeP3TRZdEwkNcp2VDEzO0Rg="
SIGNED = {"SHA256SUMS", "SHA256SUMS.sig", "t3-personal.apk"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def run(*args, **kw):
    return subprocess.check_output(args, text=True, **kw).strip()


def api(path, *args):
    return json.loads(run("gh", "api", f"repos/{REPO}/{path}", *args))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sign_apk(source, output, code, version):
    env = dict(os.environ, JAVA_HOME=str(TOOLS / "jdk"))
    env["PATH"] = env["JAVA_HOME"] + "/bin:" + os.environ["PATH"]
    info = run(BUILD / "aapt", "dump", "badging", source)
    require(
        info.startswith(
            f"package: name='dev.rjwadley.t3code' versionCode='{code}' versionName='{version}' "
        ),
        "Wrong APK identity or version",
    )
    require(
        "uses-permission: name='android.permission.REQUEST_INSTALL_PACKAGES'" in info,
        "Missing updater",
    )
    props = dict(
        line.split("=", 1)
        for line in (STATE / "signing.properties").read_text().splitlines()
        if "=" in line
    )
    signer = BUILD / "apksigner"
    run(
        signer,
        "sign",
        "--ks",
        props["storeFile"],
        "--ks-key-alias",
        props["keyAlias"],
        "--ks-pass",
        "stdin",
        "--key-pass",
        "stdin",
        "--out",
        output,
        source,
        input=props["storePassword"] + "\n" + props["keyPassword"] + "\n",
        env=env,
    )
    result = run(signer, "verify", "--print-certs", output, env=env)
    require(
        re.findall(
            r"(?:Signer #\d+|V[\d.]+ Signer:) certificate SHA-256 digest: (\w+)", result
        )
        == [CERT],
        "APK certificate mismatch",
    )


def checksums(text, version):
    hashes = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([a-zA-Z0-9][a-zA-Z0-9_.+-]*)", line)
        require(
            match and match[2] not in hashes and match[2] not in SIGNED,
            "Invalid build manifest",
        )
        hashes[match[2]] = match[1]
    expected = {
        "latest.yml",
        "latest-mac.yml",
        "latest-linux.yml",
        "source.txt",
        "rebase.patch",
        f"t3-{version}-linux-x64.tar.gz",
        f"t3-{version}-darwin-arm64.tar.gz",
        f"t3-{version}-win32-x64.zip",
        f"T3-Code-{version}-arm64.zip",
        f"T3-Personal-{version}-win-x64.zip",
        f"T3-Code-{version}-x64.exe",
        f"T3-Code-{version}-arm64.dmg",
    }
    require(expected <= hashes.keys(), "Incomplete build")
    return hashes


def sign_manifest(root, hashes):
    manifest = root / "SHA256SUMS"
    sig = root / "SHA256SUMS.sig"
    manifest.write_text("".join(f"{hashes[name]}  {name}\n" for name in sorted(hashes)))
    run(
        "openssl",
        "pkeyutl",
        "-sign",
        "-rawin",
        "-inkey",
        STATE / "release-ed25519.pem",
        "-in",
        manifest,
        "-out",
        sig,
    )
    pub = root / "public.der"
    pub.write_bytes(base64.b64decode(PUBLIC))
    run(
        "openssl",
        "pkeyutl",
        "-verify",
        "-rawin",
        "-pubin",
        "-inkey",
        pub,
        "-keyform",
        "DER",
        "-in",
        manifest,
        "-sigfile",
        sig,
    )


def version_number(release):
    match = re.fullmatch(r"v0\.2\.([1-9][0-9]*)", release["tag_name"])
    return int(match[1]) if match else -1


def validate_assets(release, hashes, partial=False):
    actual = {a["name"]: a.get("digest") for a in release["assets"]}
    if partial:
        for name in SIGNED:
            actual.pop(name, None)
    require(
        release["draft"] and actual == {n: "sha256:" + h for n, h in hashes.items()},
        "Draft assets differ from the tested build",
    )


def current(ref, number):
    require(api("branches/main")["commit"]["sha"] == ref, "Source changed")
    releases = api("releases?per_page=100")
    for release in releases:
        if not release["draft"] and not release["prerelease"]:
            require(
                0 < version_number(release) < number,
                "Refusing stale or unknown version",
            )


def prepare(root, run_id, ref, publish):
    build = api(f"actions/runs/{run_id}")
    number = build["run_number"]
    version = f"0.2.{number}"
    require(
        build["path"] == WORKFLOW
        and build["head_sha"] == ref
        and build["head_branch"] == "main"
        and build["head_repository"]["full_name"] == REPO
        and build["conclusion"] == "success"
        and build["event"]
        in (
            ["schedule", "workflow_dispatch"]
            if publish
            else ["push", "schedule", "workflow_dispatch"]
        ),
        "Not a trusted completed release run",
    )
    for name in ("personal-checksums", "personal-android-unsigned"):
        run(
            "gh",
            "run",
            "download",
            str(run_id),
            "-R",
            REPO,
            "-n",
            name,
            "-D",
            root / name,
        )
    hashes = checksums((root / "personal-checksums/checksums.txt").read_text(), version)
    apk = root / "t3-personal.apk"
    sign_apk(
        root / "personal-android-unsigned/t3-personal.apk", apk, 1000 + number, version
    )
    sign_manifest(root, {**hashes, apk.name: digest(apk)})
    print("Verified Android signature and signed checksums for", version)
    return hashes, number


def publish_draft(root):
    releases = api("releases?per_page=100")
    drafts = [
        r
        for r in releases
        if r["draft"]
        and version_number(r) > 0
        and r.get("author", {}).get("login") == "github-actions[bot]"
    ]
    if not drafts:
        return
    draft = max(drafts, key=version_number)
    ref = draft["target_commitish"]
    marker = f"Build https://github.com/{REPO}/actions/runs/"
    url = (draft.get("body") or "").strip().splitlines()[-1:]
    require(
        url and url[0].startswith(marker) and url[0][len(marker) :].isdigit(),
        "Missing workflow ID",
    )
    current(ref, version_number(draft))
    hashes, number = prepare(root, int(url[0][len(marker) :]), ref, True)
    require(number == version_number(draft), "Draft run number mismatch")
    validate_assets(draft, hashes, partial=True)
    run(
        "gh",
        "release",
        "upload",
        draft["tag_name"],
        "-R",
        REPO,
        "--clobber",
        *(root / name for name in sorted(SIGNED)),
    )
    path = f"releases/{draft['id']}"
    final = api(path)
    require(
        final["target_commitish"] == ref and final["tag_name"] == draft["tag_name"],
        "Draft changed",
    )
    validate_assets(final, {**hashes, **{n: digest(root / n) for n in SIGNED}})
    current(ref, number)
    result = api(path, "-X", "PATCH", "-F", "draft=false", "-f", "make_latest=true")
    require(not result["draft"], "Release still a draft")
    print("Published", result["html_url"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify-run", type=int)
    mode.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        if args.publish:
            publish_draft(Path(tmp))
        else:
            prepare(
                Path(tmp), args.verify_run, api("branches/main")["commit"]["sha"], False
            )
