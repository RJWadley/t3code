import contextlib
import io
import json
import os
import subprocess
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

    # --- A fork-only file that merges cleanly but calls an API upstream just changed: an adaptation, applied only to the exact inputs ---

    def adaptable_nightly(self, tag=N3):
        """The fork owns calls.txt (one commit, never touched upstream); upstream moves on elsewhere. The merge is clean."""
        self.w.fork_commit("calls.txt", "oldApi(x)\n")
        git(self.w.repo, "fetch", "-q", "origin")
        with contextlib.redirect_stderr(io.StringIO()):
            assert fork_stack.main(["build", "--repo", str(self.w.repo), "--base", self.t1, "--tip", "origin/main", "--replace"]) == 0
        self.nightly(N2)
        sha = self.nightly(tag, ("elsewhere.txt", "renamed oldApi to newApi\n"))
        git(self.w.repo, "fetch", "-q", "upstream", "tag", tag)
        return sha

    def adaptation(self, tag_sha, text="newApi(x)\n", **override):
        folder = self.res / "set"
        (folder / "resolved").mkdir(parents=True, exist_ok=True)
        (folder / "resolved" / "calls.txt.resolved").write_text(text)
        ours, base, theirs = (git(self.w.repo, "rev-parse", "origin/main:calls.txt"), "", "")
        entry = {"path": "calls.txt", "ours": ours, "base": base, "theirs": theirs, "merged": ours,
                 "resolved": git(self.w.repo, "hash-object", "-w", str(folder / "resolved" / "calls.txt.resolved")), **override}
        (folder / "manifest.json").write_text(json.dumps({"conflicts": [], "adaptations": [entry]}))

    def test_a_recorded_adaptation_changes_a_cleanly_merged_file_and_the_stack_closes_exactly_that_file_visibly(self):
        sha = self.adaptable_nightly()
        self.adaptation(sha)
        log = self.tick("--max-per-run", "5")
        self.assertIn("1 merged path(s) adapted to upstream's change from recorded inputs: calls.txt", log)
        self.assertEqual(self.builds(), [N2, N3])
        self.assertEqual(git(self.w.repo, "show", f"{self.candidate(N3)}:calls.txt"), "newApi(x)")
        subjects = git(self.w.repo, "log", "--format=%s", "refs/stack/personal").splitlines()
        self.assertEqual([s for s in subjects if s.startswith("chore(fork): reconcile")], ["chore(fork): reconcile the patch stack with its reference tree"])
        self.assertIn("calls.txt", git(self.w.repo, "log", "-1", "--format=%b", "refs/stack/personal"))

    def test_a_recorded_resolution_can_be_that_the_path_is_gone(self):
        sha = self.adaptable_nightly()
        self.adaptation(sha, resolved=None)  # an entry with no resolved file: calls.txt is removed from the reference
        log = self.tick("--max-per-run", "5")
        self.assertIn("adapted", log)
        gone = subprocess.run(["git", "cat-file", "-e", f"{self.candidate(N3)}:calls.txt"], cwd=self.w.repo, capture_output=True)
        self.assertNotEqual(gone.returncode, 0, "the recorded deletion is in the candidate")
        self.assertEqual(self.builds(), [N2, N3])

    def test_an_adaptation_for_other_inputs_is_not_applied_and_the_nightly_builds_as_merged(self):
        sha = self.adaptable_nightly()
        self.adaptation(sha, merged="e" * 40)  # written for a merge result that is not this one
        log = self.tick("--max-per-run", "5")
        self.assertNotIn("adapted", log)
        self.assertEqual(git(self.w.repo, "show", f"{self.candidate(N3)}:calls.txt"), "oldApi(x)")

    def test_an_adaptation_pinned_to_the_api_it_needs_is_not_applied_to_an_upstream_without_it(self):
        sha = self.adaptable_nightly()  # the nightly's elsewhere.txt stands in for the module that offers the new API
        pinned = git(self.w.repo, "rev-parse", f"{sha}:elsewhere.txt")
        self.adaptation(sha, requires={"elsewhere.txt": pinned})
        self.assertIn("adapted", self.tick("--max-per-run", "5"))
        self.assertEqual(git(self.w.repo, "show", f"{self.candidate(N3)}:calls.txt"), "newApi(x)")

    def test_an_adaptation_whose_required_blob_is_not_in_the_target_is_left_alone(self):
        sha = self.adaptable_nightly()
        self.adaptation(sha, requires={"elsewhere.txt": "a" * 40})  # an older upstream: the file has other content (or is absent)
        log = self.tick("--max-per-run", "5")
        self.assertNotIn("adapted", log)
        self.assertEqual(self.builds(), [N2, N3])
        self.assertEqual(git(self.w.repo, "show", f"{self.candidate(N3)}:calls.txt"), "oldApi(x)")
        self.assertNotIn("reconcile", git(self.w.repo, "log", "--format=%s", "refs/stack/personal"))

    def test_the_reconcile_commit_names_the_pr_whose_merge_retires_it(self):
        sha = self.adaptable_nightly()
        self.adaptation(sha, retire_with="owner/repo#7")
        self.tick("--max-per-run", "5")
        message = git(self.w.repo, "log", "-1", "--format=%B", "refs/stack/personal")
        self.assertIn("Fork-Adaptation-For: owner/repo#7", message.splitlines())
        self.assertIn("Files: calls.txt", message)

    def test_nothing_but_adapted_paths_may_be_closed_by_the_reconcile_commit(self):
        sha = self.adaptable_nightly()
        self.adaptation(sha)
        # a reference that differs from the replay in a path no adaptation named is still refused
        tree, _, adapted = resolutions.reference_and_adapted(self.w.repo, git(self.w.repo, "rev-parse", fork_stack.STACK_REF),
                                                           git(self.w.repo, "rev-parse", fork_stack.SYNCED_REF), git(self.w.repo, "rev-parse", "origin/main"), sha)
        self.assertEqual(adapted, {"calls.txt": ""})
        with self.assertRaises(fork_stack.StackError) as refused:
            fork_stack.plan_advance(self.w.repo, stack=git(self.w.repo, "rev-parse", fork_stack.STACK_REF), synced=git(self.w.repo, "rev-parse", fork_stack.SYNCED_REF),
                                    onto=sha, main=git(self.w.repo, "rev-parse", "origin/main"), reference=tree, adapted={"somewhere-else.txt": ""})
        self.assertEqual(refused.exception.code, fork_stack.EX_DIVERGED)

    def test_every_committed_adaptation_pins_the_upstream_api_it_needs_and_says_what_retires_it(self):
        committed = Path(resolutions.__file__).with_name("resolutions")
        found = [entry for known in resolutions.entries(committed, "adaptations").values() for entry, _ in known]
        self.assertTrue(found, "nightly 7071's adaptation is committed")
        for entry in found:
            self.assertTrue(entry.get("requires"), f"{entry['path']}: an adaptation that pins nothing recurs on any upstream with the same blobs")
            self.assertRegex(entry.get("retire_with", ""), r"^[^/#\s]+/[^/#\s]+#\d+$", entry["path"])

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
