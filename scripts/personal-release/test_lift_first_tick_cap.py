"""The supervised first-build cap goes away by itself after the first real release, once, and never before."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("lift-first-tick-cap.sh")


class LiftFirstTickCap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dropin = self.root / "unit.d" / "first-tick.conf"
        self.dropin.parent.mkdir()
        self.dropin.write_text("[Service]\nExecStart=\n")
        self.state = self.root / "nightly.json"
        self.reload_log = self.root / "reloads"
        self.report_log = self.root / "reports.log"
        (self.root / "reload.sh").write_text(f'#!/bin/bash\necho reload >> "{self.reload_log}"\n[ -e "{self.root}/reload_fails" ] && exit 1\nexit 0\n')
        (self.root / "report.sh").write_text(f'#!/bin/bash\ncat "$1" >> "{self.report_log}"\n')
        for name in ("reload.sh", "report.sh"):
            (self.root / name).chmod(0o755)
        self.env = {
            **os.environ,
            "T3_CADENCE_DROPIN": str(self.dropin),
            "T3_CADENCE_STATE_FILE": str(self.state),
            "T3_CADENCE_REPORT_DIR": str(self.root / "reports"),
            "T3_CADENCE_RELOAD_CMD": str(self.root / "reload.sh"),
            "T3_FORK_SYNC_REPORT_CMD": str(self.root / "report.sh"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self):
        return subprocess.run(["bash", str(SCRIPT)], env=self.env, capture_output=True, text=True)

    def handled(self, **entries):
        self.state.write_text(json.dumps({"handled": entries}))

    def reloads(self):
        return self.reload_log.read_text().count("reload") if self.reload_log.exists() else 0

    def test_nothing_changes_before_a_release_is_built(self):
        for handled in ({}, {"v1": {"status": "verified"}}, {"v1": {"built": None, "attempts": 1, "last_error": "boom"}}):
            self.handled(**handled)
            self.assertEqual(self.run_script().returncode, 0)
        self.assertTrue(self.dropin.exists())
        self.assertEqual(self.reloads(), 0)
        self.assertFalse(self.report_log.exists())

    def test_a_missing_or_broken_state_file_leaves_the_cap_alone(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.state.write_text("{not json")
        self.assertEqual(self.run_script().returncode, 0)
        self.assertTrue(self.dropin.exists())

    def test_the_first_built_release_lifts_the_cap_reloads_and_reports_once(self):
        self.handled(v1={"built": True, "version": "0.2.103"}, v2={"status": "verified"})
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.dropin.exists())
        self.assertFalse(self.dropin.parent.exists(), "the empty drop-in directory goes too")
        self.assertEqual(self.reloads(), 1)
        self.assertIn("`0.2.103`", self.report_log.read_text())
        # Every later tick finds nothing to do.
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.reloads(), 1)
        self.assertEqual(self.report_log.read_text().count("cap lifted"), 1)

    def test_a_failed_reload_keeps_the_cap_and_tries_again_next_tick(self):
        self.handled(v1={"built": True, "version": "0.2.103"})
        (self.root / "reload_fails").write_text("")
        done = self.run_script()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.dropin.read_text(), "[Service]\nExecStart=\n", "the drop-in is back exactly as it was")
        self.assertFalse(self.report_log.exists(), "no report for something that did not happen")
        (self.root / "reload_fails").unlink()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.report_log.read_text().count("cap lifted"), 1)


if __name__ == "__main__":
    unittest.main()
