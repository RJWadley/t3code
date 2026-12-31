"""The Mac builds EVERY release the feed lists, oldest first, even when checks were missed or the Mac was away."""

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import test_mac_fallback as base

HOOK = """#!/bin/bash
set -euo pipefail
checkout="$1"; version="$2"; out="$3"
echo "$version" >> "$HOOK_LOG"
if [[ -e "$HOOK_FAIL/$version" ]]; then rm "$HOOK_FAIL/$version"; echo "simulated build failure" >&2; exit 1; fi
""" + base.HOOK.split("checkout=\"$1\"; version=\"$2\"; out=\"$3\"\n", 1)[1]


class IndexedFixture(base.Fixture):
    """A feed that also signs versions.txt, the ascending index of everything published."""

    indexed = True

    def __init__(self, *args, **kwargs):
        self.versions = []
        super().__init__(*args, **kwargs)
        self.log = self.root / "hook.log"
        self.failing = self.root / "fail"
        self.failing.mkdir()
        self.hook.write_text(HOOK)

    def publish(self, version, source=None, patch=None):
        if version not in self.versions:
            self.versions.append(version)
        super().publish(version, source, patch)
        if not self.indexed:
            return
        for directory, upto in ((self.feed, version), (self.feed / f"v{version}", version)):
            listed = [v for v in self.versions if base_number(v) <= base_number(upto)]
            (directory / "versions.txt").write_text("".join(f"{v}\n" for v in listed))
            self.signer.sign(directory, ["source.txt", "rebase.patch", "other.bin", "versions.txt"])

    def env(self, **extra):
        return super().env(HOOK_LOG=str(self.log), HOOK_FAIL=str(self.failing), **extra)

    def built(self):
        return self.log.read_text().split() if self.log.exists() else []

    def tick(self, *args, **extra):
        """One launchd tick: the 25-minute throttle has elapsed, the failure throttle has not been touched."""
        (self.mac / "local-fallback" / "last-check").unlink(missing_ok=True)
        return self.run("run", *args, **extra)


def base_number(version):
    return int(version.rsplit(".", 1)[1])


class OrderedBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "home").mkdir()
        self.fx = IndexedFixture(self.root, version="0.2.9")

    def tearDown(self):
        self.fx.close()
        self.tmp.cleanup()

    def ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_every_release_published_between_checks_is_built_in_order(self):
        self.ok(self.fx.tick())  # the Mac's first run: the latest only
        self.assertEqual(self.fx.built(), ["0.2.9"])
        for v in ("0.2.10", "0.2.11", "0.2.12"):  # three releases while no check ran
            self.fx.next_release(v)
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10", "0.2.11", "0.2.12"])
        self.assertTrue(all(self.fx.staged(v).is_dir() for v in ("0.2.10", "0.2.11", "0.2.12")))

    def test_a_first_run_builds_only_the_latest_never_the_history(self):
        for v in ("0.2.10", "0.2.11"):
            self.fx.next_release(v)
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.11"])

    def test_nothing_is_built_twice(self):
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.ok(self.fx.tick())
        out = self.ok(self.fx.tick())
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10"])
        self.assertIn("already staged", out)

    def test_a_feed_without_an_index_still_builds_the_latest_only_as_before(self):
        self.fx.indexed = False
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.fx.next_release("0.2.11")
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.11"])

    def test_a_run_builds_at_most_the_configured_number_and_the_rest_follow(self):
        self.ok(self.fx.tick())
        for v in ("0.2.10", "0.2.11", "0.2.12", "0.2.13"):
            self.fx.next_release(v)
        self.ok(self.fx.tick(T3_FALLBACK_MAX_PER_RUN="2"))
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10", "0.2.11"])
        self.ok(self.fx.tick(T3_FALLBACK_MAX_PER_RUN="2"))
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10", "0.2.11", "0.2.12", "0.2.13"])

    def test_a_failed_version_holds_later_ones_back_then_both_build_after_the_retry(self):
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.fx.next_release("0.2.11")
        (self.fx.failing / "0.2.10").write_text("")
        self.assertNotEqual(self.fx.tick().returncode, 0)
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10"], "0.2.11 must not be built while 0.2.10 has no build")
        self.assertFalse(self.fx.staged("0.2.11").exists())
        out = self.ok(self.fx.tick())  # still inside the failure throttle: nothing starts
        self.assertIn("failed recently", out)
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10"])
        marker = self.fx.mac / "local-fallback" / "failed-0.2.10"
        old = time.time() - 7 * 3600
        os.utime(marker, (old, old))
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10", "0.2.10", "0.2.11"])
        self.assertTrue(self.fx.staged("0.2.10").is_dir() and self.fx.staged("0.2.11").is_dir())

    def test_an_unreachable_feed_builds_nothing_and_the_next_check_catches_up_in_order(self):
        self.ok(self.fx.tick())
        for v in ("0.2.10", "0.2.11"):
            self.fx.next_release(v)
        out = self.ok(self.fx.tick(T3_PERSONAL_FEED_URL="http://127.0.0.1:9/"))  # the Mac is off the network
        self.assertIn("Could not reach the feed", out)
        self.assertEqual(self.fx.built(), ["0.2.9"])
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10", "0.2.11"])

    def test_a_signed_index_that_cannot_be_fetched_is_a_retry_never_latest_only(self):
        self.ok(self.fx.tick())
        for v in ("0.2.10", "0.2.11"):
            self.fx.next_release(v)
        (self.fx.feed / "versions.txt").unlink()  # the manifest still lists it: a transient failure
        out = self.ok(self.fx.tick())
        self.assertIn("versions.txt", out)
        self.assertEqual(self.fx.built(), ["0.2.9"], "must not fall back to building only 0.2.11")
        self.fx.next_release("0.2.12")  # republished properly
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10", "0.2.11", "0.2.12"])

    def test_an_index_the_signature_does_not_cover_or_that_disagrees_is_rejected(self):
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.fx.next_release("0.2.11")
        (self.fx.feed / "versions.txt").write_text("0.2.10\n0.2.11\n0.2.12\n")  # edited after signing
        self.assertNotEqual(self.fx.tick().returncode, 0)
        (self.fx.feed / "versions.txt").write_text("0.2.9\n0.2.10\n")  # signed, but does not end with the latest
        self.fx.signer.sign(self.fx.feed, ["source.txt", "rebase.patch", "other.bin", "versions.txt"])
        self.assertNotEqual(self.fx.tick().returncode, 0)
        self.assertEqual(self.fx.built(), ["0.2.9"])

    def test_nothing_below_what_is_already_staged_is_built(self):
        self.fx.next_release("0.2.12")  # the Mac's first run builds 12 only
        self.ok(self.fx.tick())
        self.fx.versions = ["0.2.10", "0.2.11", "0.2.12"]  # an index that still lists older releases the Mac never had
        self.fx.next_release("0.2.13")
        self.ok(self.fx.tick())
        self.assertEqual(self.fx.built(), ["0.2.12", "0.2.13"])

    def test_each_queued_version_is_verified_on_its_own(self):
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.fx.next_release("0.2.11")
        patch = self.fx.feed / "v0.2.10" / "rebase.patch"
        patch.write_bytes(patch.read_bytes() + b"tampered")
        result = self.fx.tick()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Verification failed for 0.2.10", result.stdout + result.stderr)
        self.assertEqual(self.fx.built(), ["0.2.9"])
        self.assertFalse(self.fx.staged("0.2.11").exists(), "a later release does not jump a version that did not verify")

    def test_a_version_a_person_lists_in_skip_versions_no_longer_holds_the_line(self):
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.fx.next_release("0.2.11")
        (self.fx.mac / "local-fallback" / "skip-versions").write_text("0.2.10\n")
        out = self.ok(self.fx.tick())
        self.assertIn("skip-versions", out)
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.11"])

    def test_a_requested_listed_version_builds_just_that_one(self):
        self.ok(self.fx.tick())
        self.fx.next_release("0.2.10")
        self.fx.next_release("0.2.11")
        self.ok(self.fx.tick("--version", "0.2.10"))
        self.assertEqual(self.fx.built(), ["0.2.9", "0.2.10"])

    def test_a_feed_that_went_backwards_is_still_refused_as_a_replay(self):
        self.fx.next_release("0.2.12")
        self.ok(self.fx.tick())
        shutil.rmtree(self.fx.feed)
        self.fx.versions = []
        self.fx.version = "0.2.11"
        self.fx.publish("0.2.11")
        result = self.fx.tick()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("possible replay", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
