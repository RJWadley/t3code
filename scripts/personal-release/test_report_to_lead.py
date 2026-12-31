"""report-to-lead.sh never loses a report and never answers an open question with one."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("report-to-lead.sh")

FAKE_T3 = """#!/usr/bin/env bash
# Stands in for `t3`: `thread show` reports the pending count in $FAKE/pending, `thread send` appends to $FAKE/sent.
[[ "$1 $2" == "thread show" ]] && {
  [[ -e "$FAKE/unreadable" ]] && exit 1
  printf '{"thread":{"pendingRequestCount":%s}}\\n' "$(cat "$FAKE/pending")"; exit 0; }
[[ "$1 $2" == "thread send" ]] && {
  [[ -e "$FAKE/send_fails" ]] && { echo x >> "$FAKE/send_attempts"; exit 1; }
  echo "TO $3" >> "$FAKE/sent"; cat >> "$FAKE/sent"; echo "-----" >> "$FAKE/sent"; exit 0; }
exit 3
"""


class ReportToLead(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake = self.root / "fake"
        self.fake.mkdir()
        (self.fake / "pending").write_text("0")
        bin_ = self.root / "t3"
        bin_.write_text(FAKE_T3)
        bin_.chmod(bin_.stat().st_mode | stat.S_IXUSR)
        self.state = self.root / "reports"
        self.env = {
            **os.environ,
            "FAKE": str(self.fake),
            "T3_FORK_SYNC_REPORT_THREAD": "thread:lead",
            "T3_FORK_SYNC_REPORT_T3": str(bin_),
            "T3_FORK_SYNC_REPORT_STATE": str(self.state),
            "T3_FORK_SYNC_REPORT_RETRY_SLEEP": "0",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def report(self, name, body):
        path = self.root / name
        path.write_text(body)
        return path

    def run_script(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *map(str, args)], env=self.env, capture_output=True, text=True)

    def sent(self):
        path = self.fake / "sent"
        return path.read_text() if path.exists() else ""

    def queued(self):
        return sorted(p.name.split("-", 1)[1] for p in (self.state / "unsent").glob("*.md"))

    def test_delivers_a_report_and_empties_the_queue(self):
        done = self.run_script(self.report("nightly-v1-conflict.md", "stack conflict in Orchestrator.ts"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("TO thread:lead", self.sent())
        self.assertIn("Fork-sync report: nightly-v1-conflict.md", self.sent())
        self.assertIn("stack conflict in Orchestrator.ts", self.sent())
        self.assertEqual(self.queued(), [])

    def test_holds_everything_while_the_thread_has_an_open_request(self):
        (self.fake / "pending").write_text("1")
        done = self.run_script(self.report("nightly-v2-build.md", "build failed"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("open request", done.stderr)
        self.assertEqual(self.sent(), "")  # sending now would have answered it
        self.assertEqual(self.queued(), ["nightly-v2-build.md"])
        # The next tick delivers it once the request is closed.
        (self.fake / "pending").write_text("0")
        self.assertEqual(self.run_script("--flush").returncode, 0)
        self.assertIn("build failed", self.sent())
        self.assertEqual(self.queued(), [])

    def test_keeps_the_order_the_reports_were_made_in(self):
        (self.fake / "pending").write_text("2")
        self.run_script(self.report("first.md", "ONE"))
        self.run_script(self.report("second.md", "TWO"))
        (self.fake / "pending").write_text("0")
        self.assertEqual(self.run_script("--flush").returncode, 0)
        self.assertLess(self.sent().index("ONE"), self.sent().index("TWO"))

    def test_an_unreadable_thread_keeps_the_report(self):
        (self.fake / "unreadable").write_text("")
        done = self.run_script(self.report("r.md", "x"))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.sent(), "")
        self.assertEqual(self.queued(), ["r.md"])

    def test_a_failed_send_is_retried_then_kept_with_the_reports_after_it(self):
        (self.fake / "send_fails").write_text("")
        done = self.run_script(self.report("a.md", "A"))
        self.assertEqual(done.returncode, 1)
        self.assertEqual((self.fake / "send_attempts").read_text().count("x"), 3)
        self.assertEqual(self.queued(), ["a.md"])
        (self.fake / "send_fails").unlink()
        self.assertEqual(self.run_script("--flush").returncode, 0)
        self.assertEqual(self.queued(), [])

    def test_flush_with_nothing_queued_does_not_touch_the_thread(self):
        self.assertEqual(self.run_script("--flush").returncode, 0)
        self.assertEqual(self.sent(), "")

    def test_a_missing_report_is_an_error_not_a_silent_loss(self):
        self.assertEqual(self.run_script(self.root / "absent.md").returncode, 2)


if __name__ == "__main__":
    unittest.main()
