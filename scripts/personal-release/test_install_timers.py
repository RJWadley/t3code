"""install-timers.sh must never bring back the old daily nightly once the per-nightly cadence owns the builds."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("install-timers.sh")


class InstallTimers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        (self.home / ".local/share/t3-personal").mkdir(parents=True)
        bin_ = Path(self.tmp.name) / "bin"
        bin_.mkdir()
        (bin_ / "systemctl").write_text('#!/bin/bash\necho "$@" >> "$HOME/systemctl.log"\n')
        (bin_ / "systemctl").chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.home), "PATH": f"{bin_}:{os.environ['PATH']}"}

    def tearDown(self):
        self.tmp.cleanup()

    def install(self):
        done = subprocess.run(["bash", str(SCRIPT)], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        units = sorted(p.name for p in (self.home / ".config/systemd/user").iterdir())
        return units, (self.home / "systemctl.log").read_text()

    def test_without_the_marker_it_schedules_both_jobs_as_before(self):
        units, calls = self.install()
        self.assertEqual(units, ["t3-personal-nightly.service", "t3-personal-nightly.timer", "t3-personal-pull-mac.service", "t3-personal-pull-mac.timer"])
        self.assertIn("enable --now t3-personal-nightly.timer", calls)
        self.assertIn("enable --now t3-personal-pull-mac.timer", calls)

    def test_with_the_cadence_marker_it_leaves_the_daily_nightly_out(self):
        (self.home / ".local/share/t3-personal/cadence-owns-builds").write_text("")
        units, calls = self.install()
        self.assertEqual(units, ["t3-personal-pull-mac.service", "t3-personal-pull-mac.timer"])
        self.assertNotIn("nightly", calls)
        self.assertIn("enable --now t3-personal-pull-mac.timer", calls)


if __name__ == "__main__":
    unittest.main()
