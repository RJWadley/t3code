import contextlib
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fork_pr
import fork_stack
import fork_sync as sync
from test_fork_pr import ENV, PORT_SUBJECT, T1, T2, PrWorld, commit, git, small_evidence

T3 = "v0.1.0-nightly.20260103.3"
LEGACY = {"subject": PORT_SUBJECT, "reason": "predates trailers"}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.w = PrWorld(Path(self._dir.name))

    def test_a_deliberately_excluded_commit_is_never_proposed_and_says_why(self):
        w = self.w
        keep = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        skip = w.pr_commit({"feature/slop.txt": "slop\n"}, "feat: names things under Slop")
        cfg = w.write_config(exclude_commits=[{"sha": skip, "reason": "the fork has no hidden Slop settings"}])
        _, plan = w.plan("--config", cfg, expect=0)
        self.assertEqual(plan["source"]["commits"], [keep])
        self.assertEqual(plan["source"]["skipped_excluded"], [{"commit": skip, "reason": "the fork has no hidden Slop settings"}])

    def test_an_exclusion_survives_the_pr_being_rebased_because_it_also_matches_by_patch(self):
        w = self.w
        skip = w.pr_commit({"feature/slop.txt": "slop\n"}, "feat: names things under Slop")
        cfg = w.write_config(exclude_commits=[{"sha": skip, "patch_id": fork_pr.patch_id(w.up, skip),
                                               "reason": "no hidden settings on the fork"}])
        git(w.up, "checkout", "-q", "-b", "rebased", w.t1)
        for sha in (w.p1, w.p2, skip):
            git(w.up, "cherry-pick", sha, env={"GIT_COMMITTER_DATE": "2031-01-01T00:00:00"})
        twin = git(w.up, "rev-parse", "HEAD")
        git(w.up, "checkout", "-q", "main")
        w.set_pr_head(twin)
        self.assertNotEqual(twin, skip)
        _, plan = w.plan("--config", cfg, expect=0)
        self.assertEqual(plan["action"], "noop")
        self.assertEqual([e["commit"] for e in plan["source"]["skipped_excluded"]], [twin])

    def test_a_partly_excluded_commit_is_planned_with_its_left_out_paths(self):
        w = self.w
        both = w.pr_commit({"feature/d.txt": "d1\n", "hidden/useHidden.txt": "hidden\n"}, "fix: draft starts a captain")
        cfg = w.write_config(exclude_paths=[{"commit": both, "paths": ["hidden/*"], "reason": "the fork has no hidden settings"}])
        _, plan = w.plan("--config", cfg, expect=0)
        self.assertEqual(plan["source"]["commits"], [both])
        self.assertEqual(plan["source"]["partial"], {both[:11]: ["hidden/useHidden.txt"]})
        # without the exclusion the same commit is outside the ported directories
        code, stray = w.plan(expect=None)
        self.assertEqual((code, stray["review"][0]["kind"]), (sync.EX_BLOCKED, "unrelated-changes"))

    def test_a_commit_whose_every_path_is_excluded_counts_as_excluded(self):
        w = self.w
        only = w.pr_commit({"hidden/a.txt": "x\n"}, "fix: hidden only")
        cfg = w.write_config(exclude_paths=[{"commit": only, "paths": ["hidden/*"], "reason": "no hidden settings"}])
        _, plan = w.plan("--config", cfg, expect=0)
        self.assertEqual(plan["action"], "noop")
        self.assertEqual(plan["source"]["skipped_excluded"][0]["commit"], only)

    def test_every_exclusion_must_say_why_and_use_full_ids(self):
        w = self.w
        for entry, complaint in (({"exclude_commits": [{"sha": "a" * 40}]}, "lacks reason"),
                                 ({"exclude_commits": [{"sha": "abc123", "reason": "r"}]}, "40-character"),
                                 ({"legacy_ports": [{"subject": "x", "through": "b" * 40}]}, "lacks reason")):
            cfg = w.write_config(**entry)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = fork_pr.main(w.args("plan", "--config", cfg))
            self.assertEqual(code, sync.EX_ERROR)
            self.assertIn(complaint, err.getvalue())

    def test_the_real_tracked_config_is_valid_and_documents_each_choice(self):
        config = fork_pr.load_config(None, "pingdotgg/t3code#67294")
        self.assertEqual([e["sha"][:11] for e in config.exclude_commits], ["43610533f27"])
        self.assertEqual([e["commit"][:11] for e in config.exclude_paths], ["89751352959"])
        self.assertEqual(config.legacy_ports[0]["through"][:11], "96a48f2c947")
        for entry in (*config.exclude_commits, *config.exclude_paths, *config.legacy_ports, *config.adaptations):
            self.assertGreater(len(entry["reason"]), 30)

    def test_no_repeat_proposals_once_a_port_with_trailers_is_in_the_stack(self):
        w = self.w
        _, same = w.plan(expect=0)
        self.assertEqual((same["action"], same["source"]["commits"]), ("noop", []))
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        _, plan = w.plan(expect=0)
        self.assertEqual(plan["source"]["commits"], [p3], "only the new commit, never the ones already ported")


class LegacyConfigTests(unittest.TestCase):
    def setUp(self):
        small_evidence(self)
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)

    def test_a_legacy_port_named_in_the_config_is_verified_and_continued_from(self):
        w = PrWorld(Path(self._dir.name), trailers=False)
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        cfg = w.write_config(legacy_ports=[{**LEGACY, "through": w.p2}])
        _, plan = w.plan("--config", cfg, expect=0)
        self.assertEqual((plan["action"], plan["source"]["commits"]), ("port-incremental", [p3]))
        self.assertTrue(any("verified" in s for s in plan["ported"]["sources"]))

    def test_a_legacy_claim_the_port_contradicts_stops_for_review(self):
        w = PrWorld(Path(self._dir.name), trailers=False)
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        cfg = w.write_config(legacy_ports=[{**LEGACY, "through": w.p1}])
        code, plan = w.plan("--config", cfg)
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "ambiguous-ancestry"))

    def world(self, name, **kwargs):
        root = Path(self._dir.name) / name
        root.mkdir()
        return PrWorld(root, trailers=False, **kwargs)

    def test_a_claim_in_the_port_message_is_used_and_checked(self):
        right = self.world("right", claim="p2")
        _, plan = right.plan("--seed-from", right.stack_port(), expect=0)
        self.assertEqual(plan["action"], "noop")
        self.assertTrue(any("claimed head" in src and "verified" in src for src in plan["ported"]["sources"]))
        wrong = self.world("wrong", claim="p1")
        code, plan = wrong.plan("--seed-from", wrong.stack_port())
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "ambiguous-ancestry"))
        self.assertIn("contradicts", plan["reason"])


class SyncBase(unittest.TestCase):
    """fork_sync.py run --stack against PrWorld with a bare fork remote."""

    def setUp(self):
        small_evidence(self)
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.start()

    def start(self, **world):
        root = Path(self._dir.name) / f"w{len(list(Path(self._dir.name).iterdir()))}"
        root.mkdir()
        self.w = PrWorld(root, **world)
        self.fork = root / "fork.git"
        git(root, "init", "-q", "--bare", str(self.fork))
        git(self.w.repo, "push", "-q", str(self.fork), "HEAD:refs/heads/main")
        self.gate = None

    def run_sync(self, *extra, expect=0):
        err = io.StringIO()
        argv = ["run", "--channel", "nightly", "--repo", str(self.w.repo), "--upstream", str(self.w.up), "--fork", str(self.fork),
                "--state-dir", str(self.w.state), "--push", "--stack", "--pr-info", str(self.w.info), "--track-pr", "7", *extra]
        if "--no-gate" not in extra and not os.environ.get("T3_FORK_SYNC_GATE_CMD"):
            argv.append("--no-gate")
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = sync.main(argv)
        self.assertEqual(code, expect, err.getvalue())
        return err.getvalue()

    def tag_upstream(self, tag, files=None):
        self.w.up_commit(files or {"up.txt": f"{tag}\n"})
        git(self.w.up, "tag", tag)

    def candidate(self, tag):
        return git(self.fork, "rev-parse", f"refs/heads/sync/nightly/{tag}")

    def stack_subjects(self, tag):
        return git(self.w.repo, "log", "--format=%s", f"{git(self.w.up, 'rev-parse', tag)}..refs/stack/personal").splitlines()

    def stack_ids(self, tag):
        return git(self.w.repo, "rev-list", f"{git(self.w.up, 'rev-parse', tag)}..refs/stack/personal").split()

    def leaked(self, ids):
        return [c for c in ids if subprocess.run(["git", "cat-file", "-e", c], cwd=self.fork, env=ENV).returncode == 0]

    def ledger(self):
        path = self.w.state / "pr-7.json"
        return json.loads(path.read_text()) if path.exists() else {}


class AutoPortTests(SyncBase):
    def test_a_clean_incremental_update_is_ported_into_the_candidate_with_attribution(self):
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c", author="Theo")
        p4 = w.pr_commit({"feature/d.txt": "d1\n"}, "fix: d", author="Paddy")
        head = git(w.up, "rev-parse", "refs/pull/7/head")
        self.tag_upstream(T2)
        log = self.run_sync("--pr-port")
        self.assertIn("ported 2 PR commit(s)", log)
        ref = f"refs/heads/sync/nightly/{T2}"
        self.assertEqual(git(self.fork, "show", f"{ref}:feature/c.txt"), "c1")
        self.assertEqual(git(self.fork, "show", f"{ref}:feature/d.txt"), "d1")
        new = self.stack_ids(T2)[:2]
        self.assertEqual([git(w.repo, "log", "-1", "--format=%an", c) for c in new], ["Paddy", "Theo"])
        body = git(w.repo, "log", "-1", "--format=%B", new[0])
        self.assertIn(f"Upstream-PR-Commit: {p4}", body)
        self.assertIn(f"Upstream-PR-Head: {head}", body)
        self.assertNotIn("Upstream-PR-Head", git(w.repo, "log", "-1", "--format=%B", new[1]), "the head trailer sits on the last commit only")
        self.assertIn(f"Upstream-PR-Commit: {p3}", git(w.repo, "log", "-1", "--format=%B", new[1]))
        self.assertEqual(self.leaked(self.stack_ids(T2)), [], "no rewritten stack commit may be public")
        self.assertEqual(git(self.fork, "rev-list", "--parents", "-1", ref).split()[1:], [git(self.fork, "rev-parse", "main"), git(w.up, "rev-parse", T2)])
        self.assertEqual(self.ledger()["last_head"], head)

    def test_without_pr_port_the_update_is_only_planned_not_applied(self):
        w = self.w
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        self.run_sync()
        self.assertNotIn("feature/c.txt", git(self.fork, "ls-tree", "-r", "--name-only", f"refs/heads/sync/nightly/{T2}"))
        self.assertIsNone(self.ledger().get("last_head"), "a plan that was not acted on is not marked as handled")

    def test_replaying_the_same_sync_is_idempotent_and_never_ports_twice(self):
        w = self.w
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        self.run_sync("--pr-port")
        first, stack_after = self.candidate(T2), git(w.repo, "rev-parse", "refs/stack/personal")
        refs = git(self.fork, "for-each-ref")
        self.assertIn("nothing to do", self.run_sync("--pr-port"))
        log = self.run_sync("--pr-port", "--retry")
        self.assertIn("already ported", log)
        self.assertEqual((self.candidate(T2), git(w.repo, "rev-parse", "refs/stack/personal"), git(self.fork, "for-each-ref")), (first, stack_after, refs))
        self.assertEqual(self.stack_subjects(T2).count("feat: c"), 1)

    def test_a_pr_that_moves_again_adds_only_the_newest_commits(self):
        w = self.w
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        self.run_sync("--pr-port")
        p4 = w.pr_commit({"feature/d.txt": "d1\n"}, "fix: d")
        self.tag_upstream(T3)
        self.run_sync("--pr-port")
        self.assertEqual(self.stack_subjects(T3).count("feat: c"), 1)
        self.assertEqual(self.stack_subjects(T3)[0], "fix: d")
        self.assertIn(f"Upstream-PR-Commit: {p4}", git(w.repo, "log", "-1", "--format=%B", self.stack_ids(T3)[0]))

    def test_a_user_change_that_overlaps_the_update_sends_it_to_review_and_the_sync_still_goes_ahead(self):
        w = self.w
        git(w.repo, "checkout", "-q", "main")
        commit(w.repo, {"feature/a.txt": "a1-user\n"}, "fix(user): tweak a ported file", "Dee")
        git(w.repo, "push", "-q", str(self.fork), "HEAD:refs/heads/main")
        w.build_stack()
        w.pr_commit({"feature/a.txt": "a1-pr\n"}, "fix: a")
        self.tag_upstream(T2)
        with patch.object(sync, "notify") as notified:
            self.run_sync("--pr-port")
        self.assertEqual(notified.call_count, 1)
        self.assertIn("conflict", notified.call_args.args[0].read_text())
        self.assertEqual(git(self.fork, "show", f"refs/heads/sync/nightly/{T2}:feature/a.txt"), "a1-user")
        self.assertNotIn("fix: a", self.stack_subjects(T2))
        self.assertIsNone(self.ledger().get("last_head"), "a review never moves the ledger")

    def test_a_user_who_already_ported_a_pr_commit_by_hand_is_not_ported_over(self):
        w = self.w
        git(w.repo, "checkout", "-q", "main")
        commit(w.repo, {"feature/c.txt": "c1\n"}, "feat: c (copied over by hand)", "Dee")
        git(w.repo, "push", "-q", str(self.fork), "HEAD:refs/heads/main")
        w.build_stack()
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        log = self.run_sync("--pr-port")
        self.assertIn("nothing new to port", log)
        self.assertNotIn("feat: c", self.stack_subjects(T2))

    def test_changes_outside_the_ported_directories_wait_for_review(self):
        w = self.w
        w.pr_commit({"other/outside.txt": "x\n"}, "feat: elsewhere")
        self.tag_upstream(T2)
        with patch.object(sync, "notify") as notified:
            self.run_sync("--pr-port")
        self.assertIn("unrelated-changes", notified.call_args.args[0].read_text())
        self.assertNotIn("other/outside.txt", git(self.fork, "ls-tree", "-r", "--name-only", f"refs/heads/sync/nightly/{T2}"))

    def test_excluded_paths_of_a_partly_ported_commit_stay_out_of_the_candidate(self):
        w = self.w
        both = w.pr_commit({"feature/d.txt": "d1\n", "hidden/h.txt": "hidden\n"}, "fix: draft starts a captain", author="Theo")
        cfg = w.write_config(exclude_paths=[{"commit": both, "paths": ["hidden/*"], "reason": "the fork has no hidden settings"}])
        self.tag_upstream(T2)
        self.run_sync("--pr-port", "--pr-config", cfg)
        files = git(self.fork, "ls-tree", "-r", "--name-only", f"refs/heads/sync/nightly/{T2}").split()
        self.assertIn("feature/d.txt", files)
        self.assertNotIn("hidden/h.txt", files)
        self.assertIn("Not ported from this commit (tracked-prs.json): hidden/h.txt", git(w.repo, "log", "-1", "--format=%B", self.stack_ids(T2)[0]))

    def test_a_failed_gate_with_the_pr_applied_retries_without_it_and_reports_once(self):
        w = self.w
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        gate = 'test ! -e feature/c.txt || { echo "typecheck exploded on c"; exit 1; }'
        with patch.dict(os.environ, {"T3_FORK_SYNC_GATE_CMD": gate}), patch.object(sync, "notify") as notified:
            log = self.run_sync("--pr-port")
        self.assertIn("retrying without them", log)
        self.assertEqual(notified.call_count, 1)
        self.assertIn("gate-failed-with-pr", notified.call_args.args[0].read_text())
        self.assertNotIn("feature/c.txt", git(self.fork, "ls-tree", "-r", "--name-only", f"refs/heads/sync/nightly/{T2}"))
        self.assertNotIn("feat: c", self.stack_subjects(T2))
        self.assertIsNone(self.ledger().get("last_head"))

    def test_a_failed_gate_that_is_not_the_prs_fault_still_blocks(self):
        w = self.w
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        with patch.dict(os.environ, {"T3_FORK_SYNC_GATE_CMD": "exit 1"}), patch.object(sync, "notify"):
            self.run_sync("--pr-port", expect=sync.EX_BLOCKED)
        self.assertEqual([r for r in git(self.fork, "for-each-ref", "--format=%(refname)").split() if "sync/" in r], [])

    def test_an_error_after_the_candidate_never_advances_the_stack_or_the_ledger_and_the_retry_is_identical(self):
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        stack_before = git(w.repo, "rev-parse", "refs/stack/personal")
        with patch.object(fork_stack, "store_refs", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_sync("--pr-port")
        self.assertEqual(git(w.repo, "rev-parse", "refs/stack/personal"), stack_before)
        self.assertEqual(self.ledger(), {})
        self.assertFalse((w.state / "nightly.json").exists(), "the sync state did not advance either")
        published = self.candidate(T2)  # the candidate ref was pushed before the failure: the retry must reuse it, not duplicate it
        self.run_sync("--pr-port")
        self.assertEqual(self.candidate(T2), published)
        self.assertEqual(self.stack_subjects(T2).count("feat: c"), 1)
        self.assertEqual([r for r in git(self.fork, "for-each-ref", "--format=%(refname)").split() if "sync/" in r], [f"refs/heads/sync/nightly/{T2}"])
        self.assertIn(p3, git(w.repo, "log", "-1", "--format=%B", self.stack_ids(T2)[0]))


class MergeTests(SyncBase):
    def merged(self, files):
        squash = self.w.up_commit(files, "feat: captain (#7)")
        git(self.w.up, "tag", T3)
        self.w.set_info("MERGED", squash)
        return squash

    def pr_files(self):
        return {**self.w.port_files, "feature/c.txt": "c1\n"}

    def test_upstream_merging_the_pr_retires_both_the_original_and_the_incremental_ports(self):
        self.start(trailers=False)
        w = self.w
        cfg = w.write_config(legacy_ports=[{**LEGACY, "through": w.p2}])
        w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.tag_upstream(T2)
        self.run_sync("--pr-port", "--pr-config", cfg)
        self.assertIn("feat: c", self.stack_subjects(T2))
        self.assertIn(PORT_SUBJECT, self.stack_subjects(T2))
        self.merged(self.pr_files())
        log = self.run_sync("--pr-port", "--pr-config", cfg)
        self.assertIn("retire 2 port commit(s)", log)
        after = self.stack_subjects(T3)
        self.assertNotIn(PORT_SUBJECT, after)
        self.assertNotIn("feat: c", after)
        self.assertIn("feat(personal): two", after, "the fork's own commits stay")
        ref = f"refs/heads/sync/nightly/{T3}"
        self.assertEqual(git(self.fork, "show", f"{ref}:feature/c.txt"), "c1")
        # and the next sync has nothing PR-shaped left to do
        self.tag_upstream("v0.1.0-nightly.20260104.4")
        log = self.run_sync("--pr-port", "--pr-config", cfg)
        self.assertIn("noop", log)

    def test_a_personal_adaptation_inside_the_port_is_not_dropped_silently(self):
        self.start(adapted=True)
        w = self.w
        self.merged(w.port_files)
        with patch.object(sync, "notify") as notified:
            self.run_sync("--pr-config", w.write_config(), expect=sync.EX_BLOCKED)
        text = notified.call_args.args[0].read_text()
        self.assertIn("feature/a.txt", text)
        self.assertEqual([r for r in git(self.fork, "for-each-ref", "--format=%(refname)").split() if "sync/" in r], [])
        self.assertIn(PORT_SUBJECT, git(w.repo, "log", "--format=%s", "refs/stack/personal"), "nothing was retired")

    def test_accepting_upstreams_version_in_the_config_lets_the_retirement_through(self):
        self.start(adapted=True)
        w = self.w
        self.merged(w.port_files)
        cfg = w.write_config(accept_upstream_paths=[{"paths": ["feature/a.txt"], "reason": "upstream's version is what the fork wants"}])
        self.run_sync("--pr-config", cfg)
        self.assertEqual(git(self.fork, "show", f"refs/heads/sync/nightly/{T3}:feature/a.txt"), "a1")
        self.assertNotIn(PORT_SUBJECT, self.stack_subjects(T3))

    def test_a_personal_commit_that_adapts_a_pr_file_is_acknowledged_before_the_port_is_retired(self):
        w = self.w
        git(w.repo, "checkout", "-q", "main")
        commit(w.repo, {"feature/a.txt": "a1\nfork tweak\n"}, "feat(personal): tweak the ported file", "Robbie")
        git(w.repo, "push", "-q", str(self.fork), "HEAD:refs/heads/main")
        w.build_stack()
        self.merged(w.port_files)
        with patch.object(sync, "notify") as notified:
            self.run_sync()
        self.assertIn("adaptation-at-merge", notified.call_args.args[0].read_text())
        cfg = w.write_config(adaptations=[{"paths": ["feature/a.txt"], "reason": "the fork keeps its own tweak to the ported file"}])
        self.run_sync("--pr-config", cfg, "--retry")
        self.assertEqual(git(self.fork, "show", f"refs/heads/sync/nightly/{T3}:feature/a.txt"), "a1\nfork tweak")


if __name__ == "__main__":
    unittest.main()
