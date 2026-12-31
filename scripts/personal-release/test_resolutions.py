import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import fork_stack
import fork_sync as sync
import resolutions
import test_cadence as cad
from test_fork_sync import git

N1, N2, N3, N4 = cad.N1, cad.N2, cad.N3, cad.N4


class RecordedResolutionTests(cad.CadenceCase):
    def setUp(self):
        super().setUp()
        self.w.fork_commit("app.txt", "one\nmine\nthree\n")  # the fork's own change to a file upstream will also change
        git(self.w.repo, "fetch", "-q", "origin")
        with contextlib.redirect_stderr(io.StringIO()):
            assert fork_stack.main(["build", "--repo", str(self.w.repo), "--base", self.t1, "--tip", "origin/main", "--replace"]) == 0
        self.res = self.root / "res"
        patcher = patch.dict(os.environ, {"T3_FORK_SYNC_RESOLUTIONS": str(self.res)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, name, path, resolved_text, ours, base, theirs, **override):
        """A resolution set for one path, keyed on the blob ids of its three sides."""
        folder = self.res / name
        (folder / "resolved" / Path(path).parent).mkdir(parents=True, exist_ok=True)
        (folder / "resolved" / (path + resolutions.RESOLVED_SUFFIX)).write_text(resolved_text)
        blob = git(self.w.repo, "hash-object", "-w", str(folder / "resolved" / (path + resolutions.RESOLVED_SUFFIX)))
        entry = {"path": path, "ours": ours, "base": base, "theirs": theirs, "resolved": blob, **override}
        manifest = folder / "manifest.json"
        known = json.loads(manifest.read_text())["conflicts"] if manifest.exists() else []
        manifest.write_text(json.dumps({"conflicts": known + [entry]}))

    def inputs(self, path, tag_sha):
        return (git(self.w.repo, "rev-parse", f"origin/main:{path}"), git(self.w.repo, "rev-parse", f"{self.t1}:{path}"),
                git(self.w.repo, "rev-parse", f"{tag_sha}:{path}"))

    def conflicting_nightly(self, text="one\ntheirs\nthree\n"):
        self.nightly(N2)
        sha = self.w.upstream_commit("app.txt", text, tag=N3)
        git(self.w.repo, "fetch", "-q", "upstream", "tag", N3)
        return sha

    def test_a_conflict_with_a_recorded_resolution_for_exactly_these_inputs_is_resolved_and_built(self):
        sha = self.conflicting_nightly()
        self.record("set", "app.txt", "one\nmine and theirs\nthree\n", *self.inputs("app.txt", sha))
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N3])
        self.assertEqual(git(self.w.repo, "show", f"{self.candidate(N3)}:app.txt"), "one\nmine and theirs\nthree")
        self.assertEqual(len(self.problems()), 0, "nothing needed a person")

    def test_unrelated_movement_of_main_does_not_invalidate_a_resolution(self):
        sha = self.conflicting_nightly()
        self.record("set", "app.txt", "one\nmine and theirs\nthree\n", *self.inputs("app.txt", sha))
        self.w.fork_commit("personal2.txt", "added later\n")  # main moves on; the conflicted file's inputs do not
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N3])
        files = git(self.w.repo, "ls-tree", "-r", "--name-only", self.candidate(N3)).split()
        self.assertIn("personal2.txt", files)

    def test_inputs_that_moved_are_not_resolved_silently_and_the_reason_is_logged(self):
        sha = self.conflicting_nightly()
        ours, base, theirs = self.inputs("app.txt", sha)
        self.record("set", "app.txt", "one\nmine and theirs\nthree\n", ours, base, "f" * 40)  # written for another upstream version
        log = self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertEqual(self.builds(), [N2], "N3 must not be built from a resolution written for other inputs")
        self.assertIn("recorded resolution is for other inputs (moved: theirs)", log)
        self.assertEqual(len(self.problems()), 1)

    def test_every_conflicted_path_needs_its_own_recorded_resolution(self):
        self.w.fork_commit("second.txt", "a\nmine\nc\n")
        git(self.w.repo, "fetch", "-q", "origin")
        with contextlib.redirect_stderr(io.StringIO()):
            assert fork_stack.main(["build", "--repo", str(self.w.repo), "--base", self.t1, "--tip", "origin/main", "--replace"]) == 0
        self.nightly(N2)
        git(self.w.upstream, "checkout", "-q", "main")
        (self.w.upstream / "second.txt").write_text("a\ntheirs\nc\n")
        (self.w.upstream / "app.txt").write_text("one\ntheirs\nthree\n")
        git(self.w.upstream, "add", "-A")
        git(self.w.upstream, "commit", "-qm", "upstream: both")
        git(self.w.upstream, "tag", N3)
        sha = git(self.w.upstream, "rev-parse", N3)
        git(self.w.repo, "fetch", "-q", "upstream", "tag", N3)
        self.record("set", "app.txt", "one\nmine and theirs\nthree\n", *self.inputs("app.txt", sha))  # second.txt has none
        log = self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertIn("second.txt: no resolution recorded", log)
        self.assertEqual(self.builds(), [N2])

    def test_without_any_resolution_the_behaviour_is_unchanged_and_a_clean_nightly_ignores_them(self):
        self.nightly(N2)
        self.record("set", "app.txt", "x\n", "1" * 40, "2" * 40, "3" * 40)
        self.tick()
        self.assertEqual(self.builds(), [N2])
        self.nightly(N3, ("other3.txt", "x\n"))
        self.tick()
        self.assertEqual(self.builds(), [N2, N3])

    # --- A blocked tag retries by itself when a resolution lands, and a recheck of the same problem does not alert again ---

    def test_a_resolution_landing_in_the_checkout_unblocks_the_same_tag_without_main_moving(self):
        sha = self.conflicting_nightly()
        main_before = git(self.w.repo, "rev-parse", "origin/main")
        self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertEqual(self.builds(), [N2])
        self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)  # nothing changed: not rechecked, not reported again
        self.assertEqual(len(self.problems()), 1)
        self.record("set", "app.txt", "one\nmine and theirs\nthree\n", *self.inputs("app.txt", sha))  # the file lands in the checkout
        self.assertEqual(git(self.w.repo, "rev-parse", "origin/main"), main_before, "main did not move")
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N3], "the next tick retried by itself and built it once")
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N3])
        self.assertEqual(len(self.problems()), 1, "no second conflict alert on the way")
        self.assertEqual([r.name for r in self.releases()], [f"nightly-{N2}-built.md", f"nightly-{N3}-built.md"])

    def test_the_same_conflict_found_again_after_main_moves_is_one_incident_not_two_alerts(self):
        self.conflicting_nightly()
        self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.w.fork_commit("personal2.txt", "unrelated\n")  # main moves, so the tag is rechecked
        log = self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertIn("rechecked and blocked by the same conflict as before; not reported again", log)
        self.assertEqual(len(self.problems()), 1)
        self.assertIsNotNone(self.state()["blocked"]["key"])

    def test_a_blocked_record_from_before_the_resolutions_fingerprint_is_rechecked_once_without_alerting_again(self):
        self.conflicting_nightly()
        self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        state = self.state()
        legacy = dict(state["blocked"], fingerprint=state["blocked"]["fingerprint"].rsplit(":", 1)[0])
        legacy.pop("key")
        state["blocked"] = legacy  # exactly what the first release of the cadence wrote
        sync.save_state(sync.Paths(self.w.state), "nightly", state)
        log = self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertIn("not reported again", log)
        self.assertEqual(len(self.problems()), 1, "the conflict that was already reported is not reported again")
        self.assertEqual(self.state()["blocked"]["fingerprint"].count(":"), 2)

    def test_the_fingerprint_changes_with_what_is_recorded_and_only_then(self):
        root = self.root / "fp"
        (root / "set").mkdir(parents=True)
        (root / "set" / "manifest.json").write_text('{"conflicts": []}')
        first = resolutions.fingerprint(root)
        self.assertEqual(resolutions.fingerprint(root), first)
        (root / "set" / "extra").write_text("x")
        self.assertNotEqual(resolutions.fingerprint(root), first)
        self.assertEqual(resolutions.fingerprint(self.root / "absent"), resolutions.fingerprint(self.root / "absent2"))


if __name__ == "__main__":
    unittest.main()
