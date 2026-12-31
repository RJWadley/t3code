"""pull-mac.sh publishes Mac builds to the private feed in order, never skipping a built release and never going backwards."""

import base64
import os
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SCRIPT = Path(__file__).resolve().parent / "pull-mac.sh"

SSH = """#!/bin/bash
# the Mac: the last argument is the remote command, run in the fake Mac home
while [[ "$1" != robbie ]]; do shift; done; shift
[[ -e "$FAKE_MAC/offline" ]] && exit 255
cd "$FAKE_MAC" && exec bash -c "$*"
"""
RSYNC = """#!/bin/bash
src="${@: -2:1}"; dst="${@: -1}"
[[ -e "$FAKE_MAC/rsync-fails-for" && "$src" == *"$(cat "$FAKE_MAC/rsync-fails-for")"* ]] && { echo "rsync: connection lost" >&2; exit 23; }
echo "${src#robbie:}" >> "$FAKE_LOG.rsync"
cp -a "$FAKE_MAC/${src#robbie:}." "$dst"
"""
SYSTEMD_RUN = """#!/bin/bash
echo "systemd-run $*" >> "$FAKE_LOG.units"
while [[ "$1" == --* ]]; do shift; done
exec "$@"
"""
SYSTEMCTL = """#!/bin/bash
[[ "$*" == *list-units* && -e "$FAKE_MAC/unit-active" ]] && cat "$FAKE_MAC/unit-active"
exit 0
"""
# Stands in for the real publisher: logs, and like the real one refuses to go backwards or to skip a missing Mac build.
LOCAL_FEED = """import os, re, sys
from pathlib import Path
home = Path(os.environ["HOME"]) / ".local/share/t3-personal"
version = sys.argv[1]
number = int(version.split(".")[-1])
latest = home / "feed/mac/latest-mac.yml"
if latest.exists():
    current = int(re.search(r"^version: 0\\.2\\.(\\d+)$", latest.read_text(), re.M)[1])
    if current > number:
        sys.exit("Refusing rollback")
assert (home / "stage" / version / "mac" / "SHA256SUMS").exists(), "nothing was transferred"
latest.parent.mkdir(parents=True, exist_ok=True)
latest.write_text(f"version: {version}\\n")
open(os.environ["FAKE_LOG"], "a").write(version + "\\n")
"""


class PullMacTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.home = self.root / "home"
        self.t3 = self.home / ".local/share/t3-personal"
        self.mac = self.root / "mac"
        self.log = self.root / "published.log"
        self.bin = self.root / "bin"
        for directory in (self.bin, self.mac / "t3-fork/local-releases", self.t3 / "feed/mac"):
            directory.mkdir(parents=True)
        for name, body in (("ssh", SSH), ("rsync", RSYNC), ("systemd-run", SYSTEMD_RUN), ("systemctl", SYSTEMCTL)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        tools = self.home / "Projects/t3code-personal/scripts/personal-release"
        tools.mkdir(parents=True)
        (tools / "local_feed.py").write_text(LOCAL_FEED)
        (self.t3 / "feed/mac/latest-mac.yml").write_text("version: 0.2.9\n")

    def feed_has(self, *numbers):
        for n in numbers:
            (self.t3 / "feed" / f"v0.2.{n}").mkdir(exist_ok=True)

    def mac_built(self, *numbers):
        for n in numbers:
            d = self.mac / "t3-fork/local-releases" / f"0.2.{n}"
            d.mkdir(exist_ok=True)
            (d / "SHA256SUMS").write_text("sums\n")
            (d / "latest-mac.yml").write_text(f"version: 0.2.{n}\n")

    def run_pull(self, *args):
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_MAC": str(self.mac), "FAKE_LOG": str(self.log)}
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, text=True, capture_output=True, timeout=60)

    def published(self):
        return self.log.read_text().split() if self.log.exists() else []

    def mac_feed_version(self):
        return (self.t3 / "feed/mac/latest-mac.yml").read_text().strip()

    def test_every_mac_build_is_published_in_order_even_after_missed_ticks(self):
        self.feed_has(10, 11, 12)
        self.mac_built(12, 11, 10)  # built while the WSL timer never ran
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), ["0.2.10", "0.2.11", "0.2.12"])
        self.assertEqual(self.mac_feed_version(), "version: 0.2.12")

    def test_an_unbuilt_release_is_waited_for_never_overtaken(self):
        self.feed_has(10, 11, 12)
        self.mac_built(10)  # 11 and 12 are still to come, in that order
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), ["0.2.10"])
        self.mac_built(11)
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), ["0.2.10", "0.2.11"])
        self.mac_built(12)
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10", "0.2.11", "0.2.12"])

    def test_a_release_the_mac_skipped_is_bypassed_once_a_later_one_exists_and_never_published_late(self):
        self.feed_has(10, 11, 12)
        self.mac_built(10, 12)  # an older Mac script, or skip-versions, never built 11; the new one stages 12 only after 11 or a skip
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), ["0.2.10", "0.2.12"])
        self.mac_built(11)  # it turns up later: it would be a downgrade now
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10", "0.2.12"])
        self.assertEqual(self.mac_feed_version(), "version: 0.2.12")

    def test_status_says_what_is_pending_built_and_next_without_changing_anything(self):
        self.feed_has(10, 11)
        self.mac_built(11)
        out = self.run_pull("--status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("pending: 0.2.10 0.2.11", out.stdout)
        self.assertIn("mac has built: 0.2.11", out.stdout)
        self.assertIn("next to publish: 0.2.11", out.stdout)
        self.assertEqual(self.published(), [])

    def test_nothing_built_means_no_transfer_and_no_unit(self):
        self.feed_has(10)
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), [])
        self.assertFalse(Path(str(self.log) + ".units").exists())

    def test_a_rerun_publishes_nothing_twice(self):
        self.feed_has(10, 11)
        self.mac_built(10, 11)
        self.run_pull()
        self.run_pull()
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10", "0.2.11"])
        self.assertEqual(Path(str(self.log) + ".rsync").read_text().count("0.2.10"), 1, "10 was transferred once")

    def test_a_version_older_than_what_is_published_is_never_pulled(self):
        self.feed_has(8, 9, 10)
        self.mac_built(8, 9, 10)
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10"])
        (self.t3 / "feed/mac/latest-mac.yml").write_text("version: 0.2.12\n")
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10"], "no feed downgrade")
        self.assertEqual(self.mac_feed_version(), "version: 0.2.12")

    def test_a_running_pull_unit_is_left_to_finish(self):
        self.feed_has(10)
        self.mac_built(10)
        (self.mac / "unit-active").write_text("t3-mac-pull-0.2.9.service loaded active running\n")
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), [])

    def test_a_dropped_transfer_stops_the_line_and_the_retry_resumes_in_order(self):
        self.feed_has(10, 11)
        self.mac_built(10, 11)
        (self.mac / "rsync-fails-for").write_text("0.2.10")
        self.assertNotEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), [], "11 must not be published while 10 failed to arrive")
        self.assertEqual(self.mac_feed_version(), "version: 0.2.9")
        (self.mac / "rsync-fails-for").unlink()
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), ["0.2.10", "0.2.11"])

    def test_an_unreachable_mac_changes_nothing(self):
        self.feed_has(10)
        self.mac_built(10)
        (self.mac / "offline").write_text("")
        self.assertEqual(self.run_pull().returncode, 0)
        self.assertEqual(self.published(), [])
        (self.mac / "offline").unlink()
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10"])

    def test_an_old_mac_that_skipped_a_release_does_not_stall_the_new_drain(self):
        self.feed_has(10, 11)
        self.mac_built(11)  # the pre-index Mac script built only the latest
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.11"])

    def test_each_published_release_is_announced_once_to_the_lead_after_the_drain_and_never_again(self):
        # A publisher that leaves what the real one leaves: feed/mac/v<version>/ with a signed SHA256SUMS.
        pem = self.root / "key.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(pem)], check=True, capture_output=True)
        der = subprocess.run(["openssl", "pkey", "-in", str(pem), "-pubout", "-outform", "DER"], check=True, capture_output=True).stdout
        (self.home / "Projects/t3code-personal/scripts/personal-release/local_feed.py").write_text(f"""import hashlib, os, subprocess, sys
from pathlib import Path
home = Path(os.environ["HOME"]) / ".local/share/t3-personal"
v = sys.argv[1]
d = home / "feed/mac" / f"v{{v}}"
d.mkdir(parents=True)
files = {{"latest-mac.yml": f"version: {{v}}\\n", f"t3-{{v}}-darwin-arm64.tar.gz": "t", f"T3-Code-{{v}}-arm64.zip": "z"}}
for name, body in files.items():
    (d / name).write_text(body)
(d / "SHA256SUMS").write_text("".join(f"{{hashlib.sha256(b.encode()).hexdigest()}}  {{n}}\\n" for n, b in sorted(files.items())))
subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", {str(pem)!r}, "-in", str(d / "SHA256SUMS"), "-out", str(d / "SHA256SUMS.sig")], check=True)
(home / "feed/mac/latest-mac.yml").write_text(f"version: {{v}}\\n")
open(os.environ["FAKE_LOG"], "a").write(v + "\\n")
""")
        (self.bin / "t3").write_text('#!/bin/bash\n[[ "$2" == show ]] && { echo \'{"thread":{"pendingRequestCount":0}}\'; exit 0; }\nprintf "%s\\n" "$4" >> "$FAKE_LOG.sent"\n')
        (self.bin / "t3").chmod(0o755)
        os.environ["T3_RELEASE_PUBLIC"] = base64.b64encode(der).decode()
        self.addCleanup(os.environ.pop, "T3_RELEASE_PUBLIC")
        sent = Path(str(self.log) + ".sent")
        self.feed_has(10, 11)
        self.mac_built(10, 11)
        self.run_pull()
        self.assertEqual(self.published(), ["0.2.10", "0.2.11"])
        self.assertEqual([line.split()[3] for line in sent.read_text().splitlines()], ["0.2.10", "0.2.11"])
        self.run_pull()
        self.run_pull()
        self.assertEqual(len(sent.read_text().splitlines()), 2, "later ticks do not repeat it")


if __name__ == "__main__":
    unittest.main()
