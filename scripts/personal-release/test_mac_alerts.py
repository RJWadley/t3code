import base64
import hashlib
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "mac_alerts.py"
THREAD = "thread:import:0c4b4354d9fc562feaa8f26b77ab8fb9"

SSH = """#!/bin/bash
[[ -e "$FAKE/offline" ]] && exit 255
cat "$FAKE/mac-view"
"""
T3 = """#!/bin/bash
[[ -e "$FAKE/t3-down" ]] && { echo "server not running" >&2; exit 1; }
[[ "$2" == show ]] && { printf '{"thread":{"pendingRequestCount":%s}}\\n' "$(cat "$FAKE/pending" 2>/dev/null || echo 0)"; exit 0; }
msg="$4"; printf '%s\\t%s\\n' "$3" "${msg//$'\\n'/ // }" >> "$FAKE/sent.log"
"""
TRAP = """#!/bin/bash
echo called >> "$FAKE/phone.log"
"""


class AlertBase(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.home = self.root / "home"
        self.t3 = self.home / ".local/share/t3-personal"
        (self.t3 / "feed/mac").mkdir(parents=True)
        (self.t3 / "feed/mac/latest-mac.yml").write_text("version: 0.2.9\n")
        self.fake = self.root / "fake"
        self.fake.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in (("ssh", SSH), ("t3", T3), ("notify-robbie", TRAP)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.view()

    def view(self, failed=(), built=(), skip=(), log="error: the build blew up", building=None):
        lines = ["OK"]
        for version, mtime in failed:
            lines += [f"FAILED {version} {mtime}", f"LOG {version} {log}"]
        lines += [f"SKIP {v}" for v in skip] + [f"BUILT {v}" for v in built]
        if building:
            lines.append(f"BUILDING {building[0]} {building[1]}")
        (self.fake / "mac-view").write_text("\n".join(lines) + "\n")

    def feed_has(self, version, age_hours=0):
        path = self.t3 / "feed" / f"v{version}"
        path.mkdir(exist_ok=True)
        stamp = time.time() - age_hours * 3600
        os.utime(path, (stamp, stamp))

    def run_check(self, **env):
        full = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake), **env}
        return subprocess.run(["python3", "-B", str(SCRIPT), "check"], env=full, text=True, capture_output=True, timeout=60)

    def sent(self):
        path = self.fake / "sent.log"
        return [line.split("\t", 1) for line in path.read_text().splitlines()] if path.exists() else []



class AlertTests(AlertBase):
    def test_a_failed_build_is_announced_once_to_the_improvement_lead_thread_with_the_log_tail(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        self.assertEqual(self.run_check().returncode, 0)
        self.assertEqual(self.run_check().returncode, 0)
        self.run_check()
        messages = self.sent()
        self.assertEqual(len(messages), 1, "the same failure is one alert, however often the timer ticks")
        self.assertEqual(messages[0][0], THREAD)
        self.assertIn("0.2.10 failed", messages[0][1])
        self.assertIn("the build blew up", messages[0][1])
        self.assertFalse((self.fake / "phone.log").exists(), "never a phone notification")

    def test_the_mac_retrying_the_same_failure_is_the_same_incident_with_one_reminder_a_day(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        self.run_check()
        self.view(failed=[("0.2.10", 1000 + 6 * 3600)])  # the six-hour retry failed again: a new marker time, same incident
        self.run_check()
        self.assertEqual(len(self.sent()), 1)
        state = json.loads((self.t3 / "mac-alerts.json").read_text())
        state["open"]["failed:0.2.10"]["last"] = time.time() - 25 * 3600
        (self.t3 / "mac-alerts.json").write_text(json.dumps(state))
        self.run_check()
        self.assertEqual(len(self.sent()), 2)
        self.assertIn("still open", self.sent()[1][1])

    def test_recovery_is_announced_once_and_then_the_incident_is_closed(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        self.run_check()
        self.view(built=["0.2.10"])  # it built on the retry
        self.run_check()
        self.run_check()
        messages = [m[1] for m in self.sent()]
        self.assertEqual(len(messages), 2)
        self.assertIn("recovered", messages[1])
        self.assertEqual(json.loads((self.t3 / "mac-alerts.json").read_text())["open"], {})

    def test_a_release_the_mac_has_not_built_for_too_long_is_one_stalled_alert(self):
        self.feed_has("0.2.10", age_hours=7)
        self.feed_has("0.2.11", age_hours=1)
        self.run_check()
        self.run_check()
        messages = [m[1] for m in self.sent()]
        self.assertEqual(len(messages), 1)
        self.assertIn("0.2.10 has waited 7h", messages[0])
        self.assertNotIn("0.2.11", messages[0])

    def test_an_unreachable_mac_is_not_a_failure_but_a_long_wait_is_reported_as_such(self):
        self.feed_has("0.2.10", age_hours=1)
        (self.fake / "offline").write_text("")
        self.run_check()
        self.assertEqual(self.sent(), [])
        self.feed_has("0.2.10", age_hours=8)
        self.run_check()
        self.assertIn("the Mac is unreachable", self.sent()[0][1])

    def test_an_unreachable_mac_never_closes_an_incident_as_recovered(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        self.run_check()
        (self.fake / "offline").write_text("")
        self.run_check()
        self.assertEqual(len(self.sent()), 1)

    def test_a_failed_send_is_retried_not_recorded_as_sent(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        (self.fake / "t3-down").write_text("")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, "an alerting problem must never fail the release tick")
        self.assertEqual(self.sent(), [])
        (self.fake / "t3-down").unlink()
        self.run_check()
        self.run_check()
        self.assertEqual(len(self.sent()), 1)

    def test_an_open_question_on_the_thread_holds_the_alert_instead_of_answering_it(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        (self.fake / "pending").write_text("1")
        for _ in range(3):
            self.assertEqual(self.run_check().returncode, 0)
        self.assertEqual(self.sent(), [], "a message now would have been taken as the answer")
        self.assertFalse((self.t3 / "mac-alerts.json").exists(), "a held alert is not recorded as sent")
        (self.fake / "pending").write_text("0")
        self.run_check()
        self.run_check()
        self.assertEqual(len(self.sent()), 1, "announced once, as soon as the thread is free")

    def test_the_recovery_note_is_held_too_and_still_closes_the_incident_once(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        self.run_check()
        self.view(built=["0.2.10"])
        (self.fake / "pending").write_text("2")
        self.run_check()
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("failed:0.2.10", json.loads((self.t3 / "mac-alerts.json").read_text())["open"])
        (self.fake / "pending").write_text("0")
        self.run_check()
        self.run_check()
        self.assertEqual(len(self.sent()), 2)
        self.assertIn("recovered", self.sent()[1][1])
        self.assertEqual(json.loads((self.t3 / "mac-alerts.json").read_text())["open"], {})

    def test_a_live_build_is_not_a_stall_but_one_running_for_hours_is(self):
        self.feed_has("0.2.10", age_hours=12)
        self.view(building=("0.2.10", "11:11"))
        self.run_check()
        self.assertEqual(self.sent(), [], "waiting behind a build that is running is not news")
        self.view(building=("0.2.10", "1-03:04:05"))
        self.run_check()
        self.run_check()
        messages = [m[1] for m in self.sent()]
        self.assertEqual(len(messages), 1)
        self.assertIn("running for 27h", messages[0])
        self.assertIn("may be hung", messages[0])

    def test_a_failed_build_is_still_reported_while_another_release_is_building(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)], building=("0.2.11", "00:30"))
        self.run_check()
        self.assertIn("0.2.10 failed", self.sent()[0][1])

    def test_a_failure_a_person_acknowledged_in_skip_versions_is_silent(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)], skip=["0.2.10"])
        self.run_check()
        self.assertEqual(self.sent(), [])

    def test_when_nothing_is_wrong_nothing_is_said_and_no_state_is_written(self):
        self.feed_has("0.2.10")
        self.view(built=["0.2.10"])
        self.run_check()
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.t3 / "mac-alerts.json").exists())

    def test_the_thread_can_be_overridden_and_dry_run_sends_nothing(self):
        self.feed_has("0.2.10")
        self.view(failed=[("0.2.10", 1000)])
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake)}
        dry = subprocess.run(["python3", "-B", str(SCRIPT), "check", "--dry-run"], env=env, text=True, capture_output=True)
        self.assertIn("0.2.10 failed", dry.stdout)
        self.assertEqual(self.sent(), [])
        self.run_check(T3_ALERT_THREAD="thread:other")
        self.assertEqual(self.sent()[0][0], "thread:other")

    # --- the good news: a Mac release PUBLISHED in the signed feed, once per version ---

    def key(self):
        if not hasattr(self, "_public"):
            pem = self.root / "release.pem"
            subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(pem)], check=True, capture_output=True)
            der = subprocess.run(["openssl", "pkey", "-in", str(pem), "-pubout", "-outform", "DER"], check=True, capture_output=True).stdout
            self._pem, self._public = pem, base64.b64encode(der).decode()
        return self._pem, self._public

    def mac_release(self, number, sign=True, corrupt=False, point_channel=True):
        """A Mac release as local_feed.py leaves it: v0.2.N/ with the artifacts and a signed SHA256SUMS."""
        version = f"0.2.{number}"
        directory = self.t3 / "feed/mac" / f"v{version}"
        directory.mkdir(parents=True, exist_ok=True)
        files = {"latest-mac.yml": f"version: {version}\n", f"t3-{version}-darwin-arm64.tar.gz": "tar " + version, f"T3-Code-{version}-arm64.zip": "zip " + version}
        lines = []
        for name, body in files.items():
            (directory / name).write_text(body)
            lines.append(f"{hashlib.sha256(body.encode()).hexdigest()}  {name}\n")
        (directory / "SHA256SUMS").write_text("".join(sorted(lines, key=lambda l: l[66:])))
        if sign:
            pem, _ = self.key()
            subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(pem), "-in", str(directory / "SHA256SUMS"), "-out", str(directory / "SHA256SUMS.sig")], check=True, capture_output=True)
        if corrupt:
            (directory / f"T3-Code-{version}-arm64.zip").write_text("tampered")
        if point_channel:
            (self.t3 / "feed/mac/latest-mac.yml").write_text(f"version: {version}\n")

    def tick(self, command="check", **env):
        return self.run_check_command(command, T3_RELEASE_PUBLIC=self.key()[1], **env)

    def run_check_command(self, command, **env):
        full = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake), **env}
        return subprocess.run(["python3", "-B", str(SCRIPT), command], env=full, text=True, capture_output=True, timeout=60)

    def published(self):
        return [m for _, m in self.sent() if "published:" in m]

    def test_a_published_mac_release_is_announced_once_and_old_releases_never(self):
        for number in (9, 10, 11):
            self.feed_has(f"0.2.{number}")
        self.mac_release(9)  # already published before this feature existed
        self.view(built=["0.2.9", "0.2.10"])  # building is not publishing
        self.assertEqual(self.tick().returncode, 0)
        self.assertEqual(self.sent(), [], "0.2.9 is old news and 0.2.10 is only built, not published")
        self.mac_release(10)
        self.tick()
        self.tick("published")
        self.tick()
        messages = self.published()
        self.assertEqual(len(messages), 1, "one message per version however often it ticks")
        self.assertEqual(self.sent()[0][0], THREAD)
        self.assertIn("0.2.10", messages[0])
        self.assertFalse((self.fake / "phone.log").exists(), "never a phone notification")
        self.mac_release(11)
        self.tick("published")
        self.assertEqual([m.split()[3] for m in self.published()], ["0.2.10", "0.2.11"])

    def test_a_drain_that_published_several_releases_while_the_thread_was_unreachable_catches_up_in_order(self):
        for number in (9, 10, 11, 12):
            self.feed_has(f"0.2.{number}")
        self.mac_release(9)
        self.tick()
        (self.fake / "t3-down").touch()
        for number in (10, 11, 12):
            self.mac_release(number)
        result = self.tick()
        self.assertEqual(result.returncode, 0, "a send problem never fails the pull")
        self.assertEqual(self.published(), [])
        self.assertFalse(json.loads((self.t3 / "mac-published.json").read_text())["announced"], "an unsent announcement is not recorded")
        (self.fake / "t3-down").unlink()
        self.tick()
        self.tick()
        self.assertEqual([m.split()[3] for m in self.published()], ["0.2.10", "0.2.11", "0.2.12"])

    def test_a_mac_that_is_offline_or_asleep_neither_blocks_nor_fakes_the_announcement(self):
        self.feed_has("0.2.10")
        self.mac_release(9)
        self.tick()
        (self.fake / "offline").touch()
        self.tick()
        self.assertEqual(self.published(), [], "nothing is published yet")
        self.mac_release(10)
        self.tick()
        self.assertEqual(len(self.published()), 1, "the feed, not the Mac, says it is published")

    def test_an_unsigned_or_tampered_release_is_not_announced_until_it_verifies(self):
        self.feed_has("0.2.10")
        self.mac_release(9)
        self.tick()
        self.mac_release(10, sign=False)
        self.assertIn("does not verify", self.tick().stderr)
        self.mac_release(10, corrupt=True)
        self.assertIn("does not verify", self.tick().stderr)
        self.assertEqual(self.published(), [])
        self.mac_release(10)
        self.tick()
        self.assertEqual(len(self.published()), 1)

    def test_a_release_signed_by_another_key_is_not_announced(self):
        self.feed_has("0.2.10")
        self.mac_release(9)
        self.tick()
        self.mac_release(10)
        other = self.run_check_command("check", T3_RELEASE_PUBLIC=base64.b64encode(b"not a key").decode())
        self.assertEqual(other.returncode, 0)
        self.assertEqual(self.published(), [])

    def test_a_release_the_channel_file_does_not_point_at_yet_is_not_announced(self):
        self.feed_has("0.2.10")
        self.mac_release(9)
        self.tick()
        self.mac_release(10, point_channel=False)
        self.tick()
        self.assertEqual(self.published(), [])

    def test_an_open_question_on_the_thread_holds_the_announcement_and_it_is_sent_once_later(self):
        self.feed_has("0.2.10")
        self.mac_release(9)
        self.tick()
        self.mac_release(10)
        (self.fake / "pending").write_text("1")
        self.tick()
        self.assertEqual(self.published(), [])
        (self.fake / "pending").write_text("0")
        self.tick()
        self.tick()
        self.assertEqual(len(self.published()), 1)

    def test_the_since_mark_can_be_set_and_dry_run_sends_and_records_nothing(self):
        self.mac_release(9)
        self.mac_release(10)
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake), "T3_RELEASE_PUBLIC": self.key()[1], "T3_MAC_PUBLISHED_SINCE": "0.2.10"}
        out = subprocess.run(["python3", "-B", str(SCRIPT), "published", "--dry-run"], env=env, text=True, capture_output=True)
        self.assertIn("published: 0.2.10", out.stdout)
        self.assertNotIn("published: 0.2.9 ", out.stdout)
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.t3 / "mac-published.json").exists(), "a dry run records nothing, not even the since mark")
        self.assertEqual(self.tick("published", T3_MAC_PUBLISHED_SINCE="0.2.10").returncode, 0)
        self.assertEqual(len(self.published()), 1)

    def test_the_announcement_names_the_upstream_nightly_it_was_built_on(self):
        self.feed_has("0.2.10")
        self.mac_release(9)
        self.tick()
        (self.t3 / "releases.json").write_text(json.dumps({"releases": [{"version": "0.2.10", "upstream_tag": "v0.1.19-nightly.20261231.7058"}]}))
        self.mac_release(10)
        self.tick()
        self.assertIn("v0.1.19-nightly.20261231.7058", self.published()[0])


SSH_REAL = """#!/bin/bash
# Runs what the alert check sends, on the Mac stand-in, the way ssh does: the remote command line, the script on stdin.
[[ -e "$FAKE/offline" ]] && exit 255
echo "$*" >> "$FAKE/ssh-args"
HOME="$MAC_HOME" exec ${@:6}
"""


class RealQueryTests(AlertBase):
    """The query script itself runs, against a stand-in Mac home laid out like the real one."""

    def setUp(self):
        super().setUp()
        (self.bin / "ssh").write_text(SSH_REAL)
        (self.bin / "ssh").chmod(0o755)
        self.mac = self.root / "mac"
        self.fb = self.mac / "t3-fork/local-fallback"
        self.fb.mkdir(parents=True)
        (self.mac / "t3-fork/local-releases").mkdir()
        self.builder = None

    def tearDown(self):
        if self.builder:
            self.builder.kill()
            self.builder.wait()

    def run_check(self, **env):
        return super().run_check(MAC_HOME=str(self.mac), **env)

    def built(self, version):
        d = self.mac / "t3-fork/local-releases" / version
        d.mkdir(parents=True, exist_ok=True)
        (d / "SHA256SUMS").write_text("x\n")

    def start_builder(self, version):
        """A live process holding the builder's lock, as the real builder does while it works."""
        self.builder = subprocess.Popen(["sleep", "600"])
        (self.fb / "lock").mkdir()
        (self.fb / "lock/pid").write_text(f"{self.builder.pid}\n")
        (self.fb / f"build-{version}.log").write_text("vp run: 4/4 successful.\n")

    def dry(self):
        full = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake), "MAC_HOME": str(self.mac)}
        return subprocess.run(["python3", "-B", str(SCRIPT), "check", "--dry-run"], env=full, text=True, capture_output=True, timeout=60)

    def test_it_is_sent_to_sh_whatever_the_macs_login_shell_is(self):
        self.feed_has("0.2.10")
        self.run_check()
        self.assertEqual((self.fake / "ssh-args").read_text().split()[-2:], ["sh", "-s"])

    def test_a_reachable_mac_with_no_failed_build_is_reached_and_not_called_unreachable(self):
        # No failed-* file is the normal state, and it must not look like a Mac that did not answer.
        self.feed_has("0.2.10", age_hours=12)
        self.built("0.2.9")
        out = self.dry().stdout
        self.assertIn("the Mac has not built it", out)
        self.assertNotIn("unreachable", out)

    def test_a_mac_that_is_building_right_now_is_not_stalled_or_unreachable(self):
        self.feed_has("0.2.10", age_hours=12)
        self.feed_has("0.2.11", age_hours=11)
        self.start_builder("0.2.10")
        self.assertEqual(self.dry().stdout, "")
        self.run_check()
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.fake / "phone.log").exists())

    def test_a_stale_lock_whose_builder_is_gone_does_not_hide_a_real_stall(self):
        self.feed_has("0.2.10", age_hours=12)
        (self.fb / "lock").mkdir()
        (self.fb / "lock/pid").write_text("999999\n")
        self.assertIn("0.2.10 has waited 12h", self.dry().stdout)

    def test_a_failed_build_on_the_real_script_is_announced_with_its_log(self):
        self.feed_has("0.2.10")
        (self.fb / "failed-0.2.10").write_text("")
        (self.fb / "build-0.2.10.log").write_text("line 1\nerror: the real build blew up\n")
        self.run_check()
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("0.2.10 failed", self.sent()[0][1])
        self.assertIn("the real build blew up", self.sent()[0][1])

    def test_an_offline_mac_is_still_reported_as_unreachable_only_after_a_long_wait(self):
        (self.fake / "offline").write_text("")
        self.feed_has("0.2.10", age_hours=1)
        self.assertEqual(self.dry().stdout, "")
        self.feed_has("0.2.10", age_hours=8)
        self.assertIn("the Mac is unreachable", self.dry().stdout)


if __name__ == "__main__":
    unittest.main()
