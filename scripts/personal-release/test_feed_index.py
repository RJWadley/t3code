"""The feed publishes a signed index of every release it holds, and Mac releases can only be published in order."""

import base64
import hashlib
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import local_feed
import sign_release

HERE = Path(__file__).resolve().parent


class FeedIndexTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.home = self.root / "home"
        (self.home / "stage").mkdir(parents=True)
        state = self.root / "state"
        state.mkdir()
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(state / "release-ed25519.pem")], check=True, capture_output=True)
        der = subprocess.run(["openssl", "pkey", "-in", str(state / "release-ed25519.pem"), "-pubout", "-outform", "DER"], check=True, capture_output=True).stdout
        self.public = base64.b64encode(der).decode()
        for target, value in (("STATE", state), ("PUBLIC", self.public)):  # a throwaway key pair; the real private key is never touched
            patcher = patch.object(sign_release, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(local_feed, "sign_apk", lambda src, out, code, version: shutil.copyfile(src, out))
        patcher.start()
        self.addCleanup(patcher.stop)

    def stage_pc(self, number):
        version = f"0.2.{number}"
        stage = self.home / "stage" / version
        (stage / "pc").mkdir(parents=True)
        (stage / "android").mkdir()
        fork, upstream, tree = (c * 40 for c in "abc")
        (stage / "source.txt").write_text(f"Fork {fork}\nUpstream {upstream}\nTree {tree}\nVersion {version}\n")
        (stage / "rebase.patch").write_text("")
        (stage / "android/t3-personal.apk").write_bytes(b"apk")
        for name in (f"t3-{version}-linux-x64.tar.gz", f"t3-{version}-win32-x64.zip", f"T3-Personal-{version}-win-x64.zip"):
            (stage / "pc" / name).write_bytes(b"payload")
        (stage / "pc/latest.yml").write_text(f"version: {version}\n")
        (stage / "pc/latest-linux.yml").write_text(f"version: {version}\n")
        return version

    def stage_mac(self, number):
        version = f"0.2.{number}"
        mac = self.home / "stage" / version / "mac"
        mac.mkdir(parents=True, exist_ok=True)
        names = ["latest-mac.yml", f"t3-{version}-darwin-arm64.tar.gz", f"T3-Code-{version}-arm64.zip"]
        (mac / names[0]).write_text(f"version: {version}\n")
        for name in names[1:]:
            (mac / name).write_bytes(b"mac payload " + version.encode())
        (mac / "SHA256SUMS").write_text("".join(f"{hashlib.sha256((mac / n).read_bytes()).hexdigest()}  {n}\n" for n in names))
        return version

    def verify(self, directory, version):
        env = {**os.environ, "T3_FALLBACK_TEST": "1", "T3_FALLBACK_PUBLIC_KEY": self.public}
        out = subprocess.run(["node", str(HERE / "mac/verify_release.mjs"), "verify", str(directory), version], env=env, text=True, capture_output=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return dict(line.split("=", 1) for line in out.stdout.split())

    def test_each_release_carries_a_signed_ascending_index_of_everything_the_feed_holds(self):
        for number in (101, 102, 103):
            local_feed.publish(self.home, self.stage_pc(number))
        feed = self.home / "feed"
        self.assertEqual((feed / "versions.txt").read_text(), "0.2.101\n0.2.102\n0.2.103\n")
        self.assertEqual((feed / "v0.2.102/versions.txt").read_text(), "0.2.101\n0.2.102\n", "an older release's index is what it knew then, and immutable")
        for version in ("0.2.101", "0.2.102", "0.2.103"):
            sums = (feed / f"v{version}/SHA256SUMS").read_text()
            self.assertIn("  versions.txt\n", sums)
        verified = self.verify(feed, "0.2.103")
        self.assertEqual(verified["versions"], "0.2.101,0.2.102,0.2.103")
        self.assertEqual(self.verify(feed / "v0.2.101", "0.2.101")["versions"], "0.2.101")

    def test_a_replayed_publication_changes_no_index(self):
        local_feed.publish(self.home, self.stage_pc(101))
        local_feed.publish(self.home, self.stage_pc(102))
        before = (self.home / "feed/versions.txt").read_text()
        local_feed.publish(self.home, "0.2.102")
        with self.assertRaises(ValueError):  # an older version replayed is refused, and the index stays as it was
            local_feed.publish(self.home, "0.2.101")
        self.assertEqual((self.home / "feed/versions.txt").read_text(), before)

    def test_mac_releases_publish_in_order_and_never_backwards(self):
        for number in (10, 11, 12):
            self.stage_mac(number)
        local_feed.publish(self.home, "0.2.10", mac=True)
        local_feed.publish(self.home, "0.2.11", mac=True)
        local_feed.publish(self.home, "0.2.12", mac=True)
        self.assertEqual((self.home / "feed/mac/latest-mac.yml").read_text().strip(), "version: 0.2.12")
        for version in ("0.2.10", "0.2.11", "0.2.12"):
            self.assertTrue((self.home / "feed/mac" / f"v{version}").is_dir(), "every Mac release stays in the feed")

    def test_an_older_mac_release_cannot_be_published_after_a_newer_one(self):
        for number in (10, 11):
            self.stage_mac(number)
        local_feed.publish(self.home, "0.2.11", mac=True)
        with self.assertRaises(ValueError) as refused:
            local_feed.publish(self.home, "0.2.10", mac=True)
        self.assertIn("Refusing rollback", str(refused.exception))
        self.assertEqual((self.home / "feed/mac/latest-mac.yml").read_text().strip(), "version: 0.2.11")


if __name__ == "__main__":
    unittest.main()
