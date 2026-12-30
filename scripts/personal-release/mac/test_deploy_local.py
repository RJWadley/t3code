"""Tests for deploy-local.sh. The static checks run anywhere; the rest unpack, sign and swap real
bundles with the macOS tools, inside a throwaway HOME, so they only run on a Mac with clang.

    python3 -m unittest discover -s scripts/personal-release/mac -p 'test_deploy_local.py'
"""

import hashlib
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "deploy-local.sh"
OLD, NEW = "0.2.1", "0.2.9"
MAC = sys.platform == "darwin" and shutil.which("clang") is not None


def run(*args, **kw):
    return subprocess.run(args, text=True, capture_output=True, **kw)


class StaticTests(unittest.TestCase):
    def test_syntax(self):
        self.assertEqual(run("bash", "-n", str(SCRIPT)).returncode, 0)

    def test_no_visible_app_backups_and_no_automatic_database_restore(self):
        text = SCRIPT.read_text()
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r'cp -c[a-zA-Z]* "\$APP"')
        self.assertNotRegex(code, r'\$bk/[^"\s]*\.app')
        self.assertNotIn(".T3-new.app", code)
        self.assertIn("stage.noindex", code)
        self.assertNotIn("launchctl bootstrap", code)
        self.assertNotRegex(code, r'cp -c "\$bk/userdata/(statev2|state)\.sqlite')
        self.assertNotRegex(code, r"rm -f .*userdata/\{statev2")
        self.assertIn("never overwritten automatically", text)

    def test_backups_are_private_and_never_pruned(self):
        code = SCRIPT.read_text()
        self.assertIn("chmod -R go-rwx", code)
        self.assertNotRegex(code, r'rm -rf "?\$HOME/t3-fork/backups')
        self.assertNotRegex(code, r'rm -rf "?\$bk\b')


def compile_stub(path, text):
    source = path.with_suffix(".c")
    source.write_text(
        textwrap.dedent(f"""
        #include <stdio.h>
        #include <string.h>
        int main(int c, char **v) {{
          if (c > 1 && !strcmp(v[1], "--version")) puts("{text}");
          return 0;
        }}
        """)
    )
    subprocess.run(["clang", "-o", str(path), str(source)], check=True, capture_output=True)
    source.unlink()


def make_app(parent, name, version):
    app = parent / name
    (app / "Contents/MacOS").mkdir(parents=True)
    compile_stub(app / "Contents/MacOS/fixture", f"fixture {version}")
    with (app / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump(
            {
                "CFBundleIdentifier": "test.deploylocal.fixture",
                "CFBundleExecutable": "fixture",
                "CFBundleShortVersionString": version,
                "CFBundleName": "Fixture",
            },
            stream,
        )
    subprocess.run(["codesign", "--force", "--deep", "-s", "-", str(app)], check=True, capture_output=True)
    return app


def tree_hash(path):
    digest = hashlib.sha256()
    for item in sorted(Path(path).rglob("*")):
        digest.update(str(item.relative_to(path)).encode())
        if item.is_file() and not item.is_symlink():
            digest.update(item.read_bytes())
    return digest.hexdigest()


@unittest.skipUnless(MAC, "needs macOS with clang, codesign, ditto and sqlite3")
class DeployLocalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="deploylocal."))
        self.home = self.tmp / "home"
        h = self.home
        for sub in (".t3/userdata", ".t3/runtime/launcher", f".t3/runtime/versions/{OLD}", "Library/LaunchAgents", "Applications"):
            (h / sub).mkdir(parents=True)
        for db in ("statev2", "state"):
            con = sqlite3.connect(h / ".t3/userdata" / f"{db}.sqlite")
            con.execute("create table t(x)"); con.execute("insert into t values (1)"); con.commit(); con.close()
        (h / ".t3/runtime/service-state.json").write_text(f'{{"protocol": 4, "activeVersion": "{OLD}"}}')
        (h / ".t3/runtime/launcher/t3").write_text("launcher")
        (h / "Library/LaunchAgents/com.t3tools.t3code.service.plist").write_text("<plist/>")
        compile_stub(h / f".t3/runtime/versions/{OLD}/t3", f"t3 v{OLD}")
        self.app = make_app(h / "Applications", "T3 Personal.app", OLD)
        # An earlier data backup that nothing may touch.
        self.old_backup = h / "t3-fork/backups/pre-0.2.0-20260101-000000"
        (self.old_backup / "userdata").mkdir(parents=True)
        (self.old_backup / "userdata/statev2.sqlite").write_text("old data")
        # The release this run installs.
        rel = h / f"t3-fork/local-releases/{NEW}"
        rel.mkdir(parents=True)
        build = self.tmp / "build"; build.mkdir()
        server = build / f"t3-{NEW}-darwin-arm64"; server.mkdir()
        compile_stub(server / "t3", f"t3 v{NEW}")
        subprocess.run(["codesign", "--force", "-s", "-", str(server / "t3")], check=True, capture_output=True)
        subprocess.run(["tar", "-czf", str(rel / f"t3-{NEW}-darwin-arm64.tar.gz"), "-C", str(build), server.name], check=True)
        newapp = make_app(build, "T3 Code (Beta).app", NEW)
        subprocess.run(["ditto", "-c", "-k", "--keepParent", str(newapp), str(rel / f"T3-Code-{NEW}-arm64.zip")], check=True)
        (rel / "latest-mac.yml").write_text(f"version: {NEW}\n")
        names = sorted(p.name for p in rel.iterdir())
        (rel / "SHA256SUMS").write_text("".join(f"{hashlib.sha256((rel / n).read_bytes()).hexdigest()}  {n}\n" for n in names))
        self.shims = self.tmp / "shims"; self.shims.mkdir()
        self.flag = self.tmp / "flag"
        self.original_hash = tree_hash(self.app)
        self.original_inode = self.app.stat().st_ino

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self):
        return {
            "HOME": str(self.home),
            "PATH": f"{self.shims}:/usr/bin:/bin:/usr/sbin:/sbin",
            "FAKE_APP": str(self.app),
            "FLAG": str(self.flag),
        }

    def deploy(self, mode):
        return run("/bin/bash", str(SCRIPT), NEW, mode, env=self.env())

    def shim(self, name, body):
        path = self.shims / name
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    def bundles(self):
        found = []
        for root, dirs, _ in os.walk(self.home):
            for d in list(dirs):
                if d.endswith(".app"):
                    found.append(str(Path(root, d).relative_to(self.home)))
                    dirs.remove(d)
        return sorted(found)

    def stage(self):
        stage = self.home / "t3-fork/local-fallback/stage.noindex"
        return sorted(p.name for p in stage.iterdir()) if stage.exists() else []

    def result(self, name):
        return (self.home / "t3-fork/local-fallback/deploy" / name).read_text().strip()

    def backup(self):
        return Path((self.home / "t3-fork/local-fallback/deploy/last-backup").read_text().split("=", 1)[1].strip())

    def assertOriginalIntact(self):
        self.assertTrue(self.app.is_dir())
        self.assertEqual(self.app.stat().st_ino, self.original_inode)
        self.assertEqual(tree_hash(self.app), self.original_hash)
        self.assertEqual(run("codesign", "--verify", "--deep", "--strict", str(self.app)).returncode, 0)

    def test_prepare_leaves_no_app_bundle_and_archives_the_client(self):
        r = self.deploy("prepare")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.bundles(), ["Applications/T3 Personal.app"])
        self.assertEqual(self.stage(), [])
        backup = self.backup()
        self.assertEqual(oct(backup.stat().st_mode & 0o777), "0o700")
        archive = backup / f"client-T3-Personal-{OLD}.zip"
        self.assertEqual(run("unzip", "-tq", str(archive)).returncode, 0)
        self.assertTrue((backup / f"runtime/versions/{OLD}/t3").is_file())
        self.assertTrue((self.home / f".t3/runtime/versions/{NEW}/.install-complete").is_file())
        self.assertEqual((self.old_backup / "userdata/statev2.sqlite").read_text(), "old data")
        self.assertOriginalIntact()
        # The archive really holds the old client, signed.
        out = self.tmp / "unpacked"; out.mkdir()
        subprocess.run(["ditto", "-x", "-k", str(archive), str(out)], check=True)
        self.assertEqual(run("codesign", "--verify", "--deep", "--strict", str(out / "T3 Personal.app")).returncode, 0)

    def test_client_swap_succeeds_and_cleans_up(self):
        self.assertEqual(self.deploy("prepare").returncode, 0)
        r = self.deploy("client")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.result("client-result"), "CLIENT_OK")
        info = plistlib.loads((self.app / "Contents/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleShortVersionString"], NEW)
        self.assertEqual(run("codesign", "--verify", "--deep", "--strict", str(self.app)).returncode, 0)
        self.assertEqual(self.bundles(), ["Applications/T3 Personal.app"])
        self.assertEqual(self.stage(), [])
        self.assertTrue((self.backup() / f"client-T3-Personal-{OLD}.zip").is_file())
        self.assertEqual((self.old_backup / "userdata/statev2.sqlite").read_text(), "old data")

    def test_failed_placement_restores_the_original(self):
        self.assertEqual(self.deploy("prepare").returncode, 0)
        self.shim("mv", textwrap.dedent("""
            args=("$@"); n=${#args[@]}; dest=${args[$((n-1))]}; src=${args[$((n-2))]}
            if [[ "$dest" == "$FAKE_APP" && "$src" == */work.*/new/* ]]; then echo "simulated mv failure" >&2; exit 1; fi
            exec /bin/mv "$@"
        """))
        r = self.deploy("client")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.result("client-result"), "CLIENT_RESTORED")
        self.assertOriginalIntact()
        self.assertEqual(self.bundles(), ["Applications/T3 Personal.app"])
        self.assertEqual(self.stage(), [])

    def test_failed_verification_after_the_swap_restores_the_original(self):
        self.assertEqual(self.deploy("prepare").returncode, 0)
        self.shim("codesign", textwrap.dedent("""
            args=("$@"); last=${args[$((${#args[@]}-1))]}
            if [[ "$last" == "$FAKE_APP" && ! -e "$FLAG" ]]; then touch "$FLAG"; echo "simulated verify failure" >&2; exit 1; fi
            exec /usr/bin/codesign "$@"
        """))
        r = self.deploy("client")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(self.flag.exists(), "the verification failure was never injected")
        self.assertEqual(self.result("client-result"), "CLIENT_RESTORED")
        self.assertOriginalIntact()
        self.assertEqual(self.bundles(), ["Applications/T3 Personal.app"])
        self.assertEqual(self.stage(), [])
        self.assertEqual((self.old_backup / "userdata/statev2.sqlite").read_text(), "old data")

    def test_failure_before_the_swap_changes_nothing(self):
        self.assertEqual(self.deploy("prepare").returncode, 0)
        (self.home / f"t3-fork/local-releases/{NEW}/T3-Code-{NEW}-arm64.zip").write_bytes(b"not a zip")
        r = self.deploy("client")
        self.assertNotEqual(r.returncode, 0)
        self.assertOriginalIntact()
        self.assertEqual(self.bundles(), ["Applications/T3 Personal.app"])
        self.assertEqual(self.stage(), [])

    def test_refuses_while_the_client_runs(self):
        self.assertEqual(self.deploy("prepare").returncode, 0)
        running = subprocess.Popen(["/bin/bash", "-c", f'exec -a "{self.app}/Contents/MacOS/fixture" sleep 60'])
        try:
            r = self.deploy("client")
        finally:
            running.terminate(); running.wait()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertOriginalIntact()

    def test_first_install_with_no_existing_client(self):
        shutil.rmtree(self.app)
        self.assertEqual(self.deploy("prepare").returncode, 0)
        self.assertEqual(self.bundles(), [])
        r = self.deploy("client")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.bundles(), ["Applications/T3 Personal.app"])
        self.assertEqual(self.stage(), [])


if __name__ == "__main__":
    unittest.main()
