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


class AlertTests(unittest.TestCase):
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

    def view(self, failed=(), built=(), skip=(), log="error: the build blew up"):
        lines = ["OK"]
        for version, mtime in failed:
            lines += [f"FAILED {version} {mtime}", f"LOG {version} {log}"]
        lines += [f"SKIP {v}" for v in skip] + [f"BUILT {v}" for v in built]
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


if __name__ == "__main__":
    unittest.main()
