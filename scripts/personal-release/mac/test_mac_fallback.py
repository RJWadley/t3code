"""Tests for the Mac build fallback. They run anywhere with bash, git and node:
the real build is replaced by a hook, so no Mac or network is needed.

    python3 -m unittest discover -s scripts/personal-release/mac
"""

import hashlib
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "t3-local-fallback.sh"
VERIFY = HERE / "verify_release.mjs"
LITERAL = "https://github.com/RJWadley/t3code/releases/latest/download/"
FEED_FILES = [
    "packages/shared/src/cliRelease.ts",
    "apps/desktop/src/updates/personalUpdate.ts",
]
HOOK = """#!/bin/bash
set -euo pipefail
checkout="$1"; version="$2"; out="$3"
for f in packages/shared/src/cliRelease.ts apps/desktop/src/updates/personalUpdate.ts; do
  grep -qF "${T3_PERSONAL_FEED_URL}mac/" "$checkout/$f"
  ! grep -qF "releases/latest/download" "$checkout/$f"
done
grep -qx 'marker from patch' "$checkout/PATCHED"
printf 'version: %s\\nfiles:\\n  - url: T3-Code-%s-arm64.zip\\n' "$version" "$version" > "$out/latest-mac.yml"
echo cli > "$out/t3-$version-darwin-arm64.tar.gz"
echo zip > "$out/T3-Code-$version-arm64.zip"
"""


def run(*args, cwd=None, env=None, input=None, check=True):
    return subprocess.run(
        args, cwd=cwd, env=env, input=input, text=True, capture_output=True, check=check
    )


def git(cwd, *args):
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
        GIT_CONFIG_GLOBAL="/dev/null",
    )
    return run("git", *args, cwd=cwd, env=env).stdout.strip()


NODE_KEYGEN = (
    "const c=require('node:crypto'),fs=require('node:fs');"
    "const k=c.generateKeyPairSync('ed25519');"
    "fs.writeFileSync(process.argv[1],k.privateKey.export({type:'pkcs8',format:'pem'}));"
    "process.stdout.write(k.publicKey.export({type:'spki',format:'der'}).toString('base64'))"
)
NODE_SIGN = (
    "const c=require('node:crypto'),fs=require('node:fs');"
    "fs.writeFileSync(process.argv[3],c.sign(null,fs.readFileSync(process.argv[2]),"
    "c.createPrivateKey(fs.readFileSync(process.argv[1]))))"
)


class Signer:
    """Ed25519 signing through Node, so the tests also run where openssl is LibreSSL."""

    def __init__(self, directory):
        self.key = directory / "key.pem"
        self.public = run("node", "-e", NODE_KEYGEN, str(self.key)).stdout.strip()

    def sign_file(self, manifest, signature):
        run("node", "-e", NODE_SIGN, str(self.key), str(manifest), str(signature))

    def sign(self, directory, files):
        manifest = directory / "SHA256SUMS"
        manifest.write_text(
            "".join(
                f"{hashlib.sha256((directory / n).read_bytes()).hexdigest()}  {n}\n"
                for n in sorted(files)
            )
        )
        self.sign_file(manifest, directory / "SHA256SUMS.sig")


class Fixture:
    """A fork repo, a signed feed, and an http server for it."""

    def __init__(self, root, version="0.2.9", signer=None):
        self.root = root
        self.version = version
        self.signer = signer or Signer(root)
        self.repo = root / "fork"
        self.feed = root / "feed"
        self.mac = root / "mac-root"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for name in FEED_FILES:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'export const URL =\n  "{LITERAL}";\n')
        (self.repo / ".env.example").write_text("x=1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "fork")
        self.fork = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "PATCHED").write_text("marker from patch\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "rebased")
        self.tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        self.patch = subprocess.check_output(
            ["git", "diff", "--binary", "--no-renames", self.fork, "HEAD"], cwd=self.repo
        )
        self.upstream = "b" * 40
        self.publish(version)
        hook = root / "hook.sh"
        hook.write_text(HOOK)
        hook.chmod(0o755)
        self.hook = hook
        self.httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(_Quiet, directory=str(self.feed)),
        )
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"

    def source_text(self, version=None, tree=None):
        return (
            f"Fork {self.fork}\nUpstream {self.upstream}\n"
            f"Tree {tree or self.tree}\nVersion {version or self.version}\n"
        )

    def publish(self, version, source=None, patch=None):
        """Write the feed root and an immutable v<version>/ directory, both signed."""
        for directory in (self.feed, self.feed / f"v{version}"):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "source.txt").write_text(source or self.source_text(version))
            (directory / "rebase.patch").write_bytes(self.patch if patch is None else patch)
            (directory / "other.bin").write_bytes(b"other")
            self.signer.sign(directory, ["source.txt", "rebase.patch", "other.bin"])

    def env(self, **extra):
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root / "home"),
            "T3_FALLBACK_TEST": "1",
            "T3_FALLBACK_ROOT": str(self.mac),
            "T3_FALLBACK_NODE": shutil.which("node"),
            "T3_FALLBACK_PUBLIC_KEY": self.signer.public,
            "T3_FALLBACK_GIT_URL": f"file://{self.repo}",
            "T3_FALLBACK_BUILD_HOOK": str(self.hook),
            "T3_PERSONAL_FEED_URL": self.url,
            **extra,
        }

    def run(self, *args, **extra):
        return run("bash", str(SCRIPT), *args, env=self.env(**extra), check=False)

    def staged(self, version=None):
        return self.mac / "local-releases" / (version or self.version)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "home").mkdir()
        self.fx = Fixture(self.root)

    def tearDown(self):
        self.fx.close()
        self.tmp.cleanup()

    def test_builds_and_stages_from_signed_feed(self):
        result = self.fx.run("run")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        staged = self.fx.staged()
        self.assertEqual(
            sorted(p.name for p in staged.iterdir()),
            [
                "SHA256SUMS",
                "T3-Code-0.2.9-arm64.zip",
                "latest-mac.yml",
                "t3-0.2.9-darwin-arm64.tar.gz",
            ],
        )
        # The staged sums verify with the stock tool, and are in sha256sum format.
        check = run("sha256sum", "--check", "--strict", "SHA256SUMS", cwd=staged, check=False)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(len((staged / "SHA256SUMS").read_text().splitlines()), 3)
        # The checkout is removed afterwards.
        self.assertFalse((self.fx.mac / "local-build" / "0.2.9").exists())
        # Second run: staged already (forced past the throttle).
        again = self.fx.run("run", "--force")
        self.assertEqual(again.returncode, 0)
        self.assertIn("already staged", again.stdout)

    def test_check_mode(self):
        self.assertIn("0.2.9 not staged", self.fx.run("check").stdout)
        self.fx.run("run")
        self.assertIn("0.2.9 staged", self.fx.run("check").stdout)

    def test_throttle(self):
        self.fx.run("run")
        again = self.fx.run("run")
        self.assertIn("Checked recently", again.stdout)

    def assertRejected(self, message=None):
        result = self.fx.run("run", "--force")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.fx.staged().exists())
        self.assertFalse(list((self.fx.mac / "local-releases").glob(".staging-*")))
        if message:
            self.assertIn(message, result.stderr)

    def test_rejects_tampered_patch(self):
        (self.fx.feed / "v0.2.9" / "rebase.patch").write_bytes(self.fx.patch + b"\n# x\n")
        self.assertRejected("Verification failed")

    def test_rejects_tampered_source(self):
        (self.fx.feed / "source.txt").write_text(self.fx.source_text(tree="c" * 40))
        self.assertRejected("did not verify")

    def test_rejects_wrong_signer(self):
        other = Signer(self.root / "home")
        other.sign(self.fx.feed, ["source.txt", "rebase.patch", "other.bin"])
        self.assertRejected("did not verify")

    def test_rejects_signed_tree_that_does_not_match(self):
        # Properly signed, but the patch does not produce the signed tree.
        self.fx.publish("0.2.9", source=self.fx.source_text(tree="d" * 40))
        self.assertRejected("does not match the signed tree")

    def test_rejects_version_mismatch_in_versioned_dir(self):
        # The immutable v0.2.9/ directory carries a (signed) source for another version.
        self.fx.publish("0.2.9")
        (self.fx.feed / "v0.2.9" / "source.txt").write_text(self.fx.source_text("0.2.8"))
        self.fx.signer.sign(self.fx.feed / "v0.2.9", ["source.txt", "rebase.patch", "other.bin"])
        self.assertRejected("Verification failed")

    def test_rejects_replay_of_older_version(self):
        (self.fx.mac / "local-releases" / "0.2.10").mkdir(parents=True)
        result = self.fx.run("run")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("possible replay", result.stderr)
        self.assertFalse(self.fx.staged().exists())

    def test_failed_build_is_not_retried_immediately(self):
        failing = self.root / "fail.sh"
        failing.write_text("#!/bin/bash\nexit 3\n")
        failing.chmod(0o755)
        first = self.fx.run("run", T3_FALLBACK_BUILD_HOOK=str(failing))
        self.assertNotEqual(first.returncode, 0)
        self.assertFalse(self.fx.staged().exists())
        (self.fx.mac / "local-fallback" / "last-check").unlink()
        second = self.fx.run("run")
        self.assertEqual(second.returncode, 0)
        self.assertIn("failed recently", second.stdout)
        third = self.fx.run("run", "--force")
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertTrue(self.fx.staged().exists())

    def test_offline_feed_is_not_an_error(self):
        self.fx.close()  # nothing listens on the feed's port any more
        result = self.fx.run("run")
        self.assertEqual(result.returncode, 0)
        self.assertIn("will retry", result.stdout)

    def test_requires_feed_url(self):
        env = self.fx.env()
        del env["T3_PERSONAL_FEED_URL"]
        result = run("bash", str(SCRIPT), "run", env=env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("T3_PERSONAL_FEED_URL", result.stderr)

    def test_feed_url_from_state_file(self):
        state = self.fx.mac / "local-fallback"
        state.mkdir(parents=True)
        (state / "feed-url").write_text(self.fx.url + "\n")
        env = self.fx.env()
        del env["T3_PERSONAL_FEED_URL"]
        env["T3_FALLBACK_BUILD_HOOK"] = str(self.root / "state-hook.sh")
        hook = self.root / "state-hook.sh"
        hook.write_text(HOOK.replace("${T3_PERSONAL_FEED_URL}", self.fx.url))
        hook.chmod(0o755)
        result = run("bash", str(SCRIPT), "run", env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_production_requires_https(self):
        env = self.fx.env()
        del env["T3_FALLBACK_TEST"]
        result = run("bash", str(SCRIPT), "run", env=env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("https", result.stderr)

    def test_no_private_hostname_in_repo_files(self):
        for path in HERE.iterdir():
            if path.is_file() and path.suffix != ".pyc":
                text = path.read_text()
                # Built from pieces so this file does not contain the strings it forbids.
                self.assertNotIn("ts" + ".net", text, path.name)
                self.assertNotIn("computer" + "-wsl", text, path.name)


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.signer = Signer(self.root)
        (self.root / "source.txt").write_text(
            "Fork " + "a" * 40 + "\nUpstream " + "b" * 40 + "\nTree " + "c" * 40 + "\nVersion 0.2.5\n"
        )
        (self.root / "rebase.patch").write_text("")
        self.signer.sign(self.root, ["source.txt", "rebase.patch"])

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self, *args, public=None):
        env = dict(
            os.environ,
            T3_FALLBACK_TEST="1",
            T3_FALLBACK_PUBLIC_KEY=public or self.signer.public,
        )
        return run("node", str(VERIFY), args[0], str(self.root), *args[1:], env=env, check=False)

    def test_latest_and_verify(self):
        out = self.verify("latest")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), [
            "version=0.2.5", "fork=" + "a" * 40, "upstream=" + "b" * 40, "tree=" + "c" * 40,
        ])  # fmt: skip
        self.assertEqual(self.verify("verify", "0.2.5").returncode, 0)
        self.assertNotEqual(self.verify("verify", "0.2.6").returncode, 0)

    def test_pinned_key_is_the_signers_key(self):
        text = (HERE.parent / "sign_release.py").read_text()
        public = next(
            line.split('"')[1] for line in text.splitlines() if line.startswith("PUBLIC = ")
        )
        self.assertIn(f'"{public}"', VERIFY.read_text())

    def test_wrong_key_and_tampering(self):
        (self.root / "other").mkdir()
        other = Signer(self.root / "other")
        self.assertNotEqual(self.verify("latest", public=other.public).returncode, 0)
        sig = bytearray((self.root / "SHA256SUMS.sig").read_bytes())
        sig[0] ^= 1
        (self.root / "SHA256SUMS.sig").write_bytes(bytes(sig))
        self.assertNotEqual(self.verify("latest").returncode, 0)

    def test_malformed_source_and_manifest(self):
        for text in (
            "Fork x\n",
            "Fork " + "a" * 40 + "\nUpstream " + "b" * 40 + "\nTree " + "c" * 40 + "\nVersion 0.3.5\n",
            "Fork " + "a" * 40 + "\nUpstream " + "b" * 40 + "\nTree " + "c" * 40 + "\nVersion 0.2.5",
            "Fork " + "a" * 40 + "\nUpstream " + "b" * 40 + "\nTree " + "c" * 40 + "\nVersion 0.2.5\nDesktop true\n",
        ):  # fmt: skip
            (self.root / "source.txt").write_text(text)
            self.signer.sign(self.root, ["source.txt", "rebase.patch"])
            self.assertNotEqual(self.verify("latest").returncode, 0, text)
        # Duplicate and unlisted names.
        for lines in (
            "a" * 64 + "  source.txt\n" + "a" * 64 + "  source.txt\n",
            "a" * 64 + "  source.txt\n",
        ):
            (self.root / "SHA256SUMS").write_text(lines)
            self.signer.sign_file(self.root / "SHA256SUMS", self.root / "SHA256SUMS.sig")
            self.assertNotEqual(self.verify("latest").returncode, 0)

    def test_production_ignores_key_override(self):
        env = dict(os.environ, T3_PERSONAL_FEED_URL="", T3_FALLBACK_PUBLIC_KEY=self.signer.public)
        env.pop("T3_FALLBACK_TEST", None)
        result = run("node", str(VERIFY), "latest", str(self.root), env=env, check=False)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
