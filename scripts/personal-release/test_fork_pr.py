import contextlib
import io
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fork_pr
import fork_stack
import fork_sync as sync

ENV = {**os.environ, "GIT_COMMITTER_NAME": "Cee", "GIT_COMMITTER_EMAIL": "cee@example.com",
       "T3_FORK_SYNC_SKIP_RELEASE_CHECK": "1"}
T1, T2 = "v0.1.0-nightly.20260101.1", "v0.1.0-nightly.20260102.2"
PORT_SUBJECT = "feat(captain): port of the PR"


def git(cwd, *args, env=None):
    proc = subprocess.run(["git", *args], cwd=cwd, env={**ENV, **(env or {})}, text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def commit(repo, files, message, author="Ann"):
    for name, text in files.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(repo, "add", name)
    git(repo, "commit", "-qm", message, env={"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": f"{author.lower()}@example.com"})
    return git(repo, "rev-parse", "HEAD")


class PrWorld:
    """An upstream whose PR #7 adds two files, and a fork whose stack carries a port of that PR."""

    def __init__(self, root: Path, trailers: bool = True, adapted: bool = False, claim: str | None = None):
        self.root = root
        self.up = root / "upstream"
        self.up.mkdir()
        git(self.up, "init", "-q", "-b", "main")
        commit(self.up, {"core.txt": "core\n"}, "upstream: core", "Up")
        git(self.up, "tag", T1)
        self.t1 = git(self.up, "rev-parse", "HEAD")
        git(self.up, "checkout", "-q", "-b", "pr")
        self.p1 = commit(self.up, {"feature/a.txt": "a1\n"}, "feat: a", "Theo")
        self.p2 = commit(self.up, {"feature/b.txt": "b1\n"}, "feat: b", "Paddy")
        git(self.up, "checkout", "-q", "main")
        self.set_pr_head(self.p2)
        self.state = root / "state"
        self.info = root / "info.json"
        self.set_info("OPEN")
        self.repo = root / "repo"
        git(root, "clone", "-q", str(self.up), str(self.repo))
        git(self.repo, "remote", "add", "upstream", str(self.up))
        commit(self.repo, {"personal.txt": "p1\n"}, "feat(personal): one", "Robbie")
        body = PORT_SUBJECT
        if trailers:
            body += "\n\n" + fork_pr.trailer_block("upstream", 7, self.p2, [self.p1, self.p2])
        elif claim:
            body += f"\n\nPort of the PR through {getattr(self, claim)} as one feature."
        self.port_files = {"feature/a.txt": "a1\n", "feature/b.txt": "b1\n"}  # what the PR (and upstream's squash) hold
        # an adapted port differs from the PR inside the port commit itself, as a real port made against a newer upstream does
        commit(self.repo, {**self.port_files, **({"feature/a.txt": "a1\nadapted\n"} if adapted else {})}, body, "Robbie")
        commit(self.repo, {"personal.txt": "p1\np2\n"}, "feat(personal): two", "Robbie")
        self.build_stack()

    def build_stack(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = fork_stack.main(["build", "--repo", str(self.repo), "--base", self.t1, "--tip", "HEAD", "--replace"])
        assert code == 0

    def stack_port(self):
        return [c for c in git(self.repo, "rev-list", "--reverse", f"{self.t1}..refs/stack/personal").split()
                if git(self.repo, "log", "-1", "--format=%s", c) == PORT_SUBJECT][0]

    def write_config(self, **entry):
        path = self.root / "tracked.json"
        path.write_text(json.dumps({"version": 1, "prs": {"upstream#7": entry}}))
        return str(path)

    def set_pr_head(self, sha):
        git(self.up, "update-ref", "refs/pull/7/head", sha)

    def set_info(self, state, merge_commit=None):
        self.info.write_text(json.dumps({"state": state, "merge_commit": merge_commit}))

    def pr_commit(self, files, message, author="Theo"):
        git(self.up, "checkout", "-q", "pr")
        sha = commit(self.up, files, message, author)
        git(self.up, "checkout", "-q", "main")
        self.set_pr_head(sha)
        return sha

    def up_commit(self, files, message="upstream: change"):
        git(self.up, "checkout", "-q", "main")
        return commit(self.up, files, message, "Up")

    def pr_merge_main(self):
        git(self.up, "checkout", "-q", "pr")
        git(self.up, "merge", "-q", "--no-edit", "main")
        sha = git(self.up, "rev-parse", "HEAD")
        git(self.up, "checkout", "-q", "main")
        self.set_pr_head(sha)
        return sha

    def args(self, command, *extra):
        return [command, "--pr", "7", "--repo", str(self.repo), "--upstream", str(self.up), "--state-dir", str(self.state),
                "--pr-info", str(self.info), *extra]

    def plan(self, *extra, expect=None, command="plan"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fork_pr.main(self.args(command, *extra))
        if expect is not None:
            assert code == expect, f"exit {code}, wanted {expect}: {err.getvalue()} {out.getvalue()}"
        text = out.getvalue()
        return code, (json.loads(text[text.index("{"):]) if "{" in text else None)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.w = PrWorld(Path(self._dir.name))

    def test_a_head_that_is_already_ported_is_a_noop(self):
        _, plan = self.w.plan(expect=0)
        self.assertEqual(plan["action"], "noop")
        self.assertIn("already ported", plan["reason"])
        self.assertEqual(plan["ported"]["heads"], [self.w.p2])

    def test_incremental_update_takes_only_new_commits_and_skips_merges_and_upstream_adopted(self):
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        p4 = w.pr_commit({"feature/d.txt": "d1\n"}, "feat: d")
        w.up_commit({"feature/d.txt": "d1\n"}, "upstream adopts d on its own")  # same patch as p4, different commit
        w.up_commit({"core.txt": "core\nmore\n"}, "upstream: more")
        w.pr_merge_main()  # the PR branch merged main in: those commits are not the PR's
        head = git(w.up, "rev-parse", "refs/pull/7/head")
        _, plan = w.plan(expect=0)
        self.assertEqual(plan["action"], "port-incremental")
        self.assertEqual(plan["source"]["commits"], [p3])
        self.assertEqual(plan["source"]["skipped_upstream"], [p4])
        self.assertEqual(plan["source"]["head"], head)
        self.assertEqual(plan["source"]["base"], w.p2)
        trailers = plan["trailers"].splitlines()
        self.assertEqual(trailers[0], "Upstream-PR: upstream#7")
        self.assertEqual(trailers[1], f"Upstream-PR-Head: {head}")
        self.assertEqual(sorted(l.split(": ")[1] for l in trailers[2:]), sorted([w.p1, w.p2, p3]))

    def test_nothing_new_after_only_merges_is_a_noop(self):
        self.w.up_commit({"core.txt": "core\nmore\n"})
        self.w.pr_merge_main()
        _, plan = self.w.plan(expect=0)
        self.assertEqual(plan["action"], "noop")
        self.assertEqual(plan["source"]["commits"], [])

    def test_a_rebased_pr_is_matched_by_patch_so_ported_commits_are_not_ported_twice(self):
        w = self.w
        git(w.up, "checkout", "-q", "-b", "pr2", w.t1)
        env = {"GIT_COMMITTER_DATE": "2030-01-01T00:00:00"}
        for sha in (w.p1, w.p2):
            git(w.up, "cherry-pick", sha, env=env)
        p3 = commit(w.up, {"feature/c.txt": "c1\n"}, "feat: c", "Theo")
        git(w.up, "checkout", "-q", "main")
        w.set_pr_head(p3)
        rebased = git(w.up, "rev-list", "--reverse", f"{w.t1}..pr2").split()
        _, plan = w.plan(expect=0)
        self.assertEqual(plan["action"], "port-incremental")
        self.assertEqual(plan["source"]["commits"], [p3])
        self.assertEqual(plan["source"]["skipped_duplicates"], rebased[:2])

    def test_a_rewritten_pr_whose_ported_patch_changed_stops_for_review(self):
        w = self.w
        git(w.up, "checkout", "-q", "-b", "pr3", w.t1)
        commit(w.up, {"feature/a.txt": "a1\n"}, "feat: a", "Theo")
        tampered = commit(w.up, {"feature/b.txt": "b1 changed after the port\n"}, "feat: b", "Paddy")
        git(w.up, "checkout", "-q", "main")
        w.set_pr_head(tampered)
        code, plan = w.plan()
        self.assertEqual(code, sync.EX_BLOCKED)
        self.assertEqual(plan["review"][0]["kind"], "ambiguous-ancestry")
        self.assertIn("rewritten", plan["reason"])

    def test_commits_outside_the_ported_directories_need_review_until_approved(self):
        w = self.w
        p3 = w.pr_commit({"other/outside.txt": "x\n"}, "feat: touches something else")
        code, plan = w.plan()
        self.assertEqual(code, sync.EX_BLOCKED)
        self.assertEqual(plan["review"][0]["kind"], "unrelated-changes")
        self.assertEqual(plan["review"][0]["files"], ["other/outside.txt"])
        _, approved = w.plan("--scope", "other/*", expect=0)
        self.assertEqual(approved["action"], "port-incremental")
        self.assertEqual(approved["source"]["commits"], [p3])

    def test_a_new_commit_that_conflicts_with_the_stack_names_the_commit_and_files(self):
        w = self.w
        git(w.repo, "checkout", "-q", "main")
        commit(w.repo, {"feature/a.txt": "a1-personal\n"}, "feat(personal): tweak the ported file", "Robbie")
        w.build_stack()
        p3 = w.pr_commit({"feature/a.txt": "a1-pr\n"}, "fix: a")
        code, plan = w.plan()
        self.assertEqual(code, sync.EX_BLOCKED)
        item = plan["review"][0]
        self.assertEqual((item["kind"], item["files"], item["commits"]), ("conflict", ["feature/a.txt"], [p3]))

    def test_merged_upstream_and_verified_retires_the_port(self):
        w = self.w
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        _, plan = w.plan(expect=0)
        self.assertEqual(plan["action"], "drop")
        self.assertEqual(plan["drop"], [w.stack_port()])
        self.assertIn("same patch", plan["source"]["verified"])

    def reconcile_commit(self, trailer):
        w = self.w
        body = "chore(fork): reconcile the patch stack with its reference tree\n\nFiles: feature/a.txt" + (f"\n\n{trailer}" if trailer else "")
        commit(w.repo, {"feature/a.txt": "a1\nadapted to a newer upstream API\n"}, body, "fork-stack")
        w.build_stack()
        return [c for c in git(w.repo, "rev-list", "--reverse", f"{w.t1}..refs/stack/personal").split()
                if git(w.repo, "log", "-1", "--format=%s", c).startswith("chore(fork): reconcile")][0]

    def test_a_reconcile_commit_made_for_the_ports_files_is_retired_with_the_port_when_the_pr_merges(self):
        w = self.w
        reconcile = self.reconcile_commit(f"{fork_stack.ADAPTATION_TRAILER}: upstream#7")
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        _, plan = w.plan(expect=0)
        self.assertEqual(plan["action"], "drop")
        self.assertEqual(sorted(plan["drop"]), sorted([w.stack_port(), reconcile]))

    def test_a_reconcile_commit_without_the_trailer_still_stops_the_retirement_for_a_person(self):
        w = self.w
        self.reconcile_commit("")
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        code, plan = w.plan()
        self.assertEqual(code, sync.EX_BLOCKED)
        self.assertEqual(plan["review"][0]["kind"], "adaptation-at-merge")

    def test_a_trailer_for_another_pr_does_not_retire_a_reconcile_commit(self):
        w = self.w
        self.reconcile_commit(f"{fork_stack.ADAPTATION_TRAILER}: upstream#99")
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        code, plan = w.plan()
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "adaptation-at-merge"))

    def test_a_port_commit_that_also_holds_fork_compatibility_is_not_retired_with_the_pr(self):
        w = self.w
        body = "feat(captain): port plus compat\n\n" + fork_pr.trailer_block("upstream", 7, w.p2, [w.p1, w.p2])
        commit(w.repo, {"apps/server/src/persistence/MigrationsFork/195_Mine.ts": "export default 1;\n"}, body, "Robbie")
        w.build_stack()
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        code, plan = w.plan()
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "compat-in-port"))
        self.assertIn("MigrationsFork/195_Mine.ts", plan["review"][0]["files"][0])

    def test_a_merge_that_changed_the_content_stops_for_review(self):
        w = self.w
        squash = w.up_commit({"feature/a.txt": "a1 edited by the maintainers\n", "feature/b.txt": "b1\n"}, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        code, plan = w.plan()
        self.assertEqual(code, sync.EX_BLOCKED)
        self.assertEqual(plan["review"][0]["kind"], "content-mismatch")
        self.assertEqual(plan["review"][0]["files"], ["feature/a.txt"])

    def test_merged_but_not_in_the_target_yet_waits_and_closed_needs_review(self):
        w = self.w
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        w.set_info("MERGED", squash)
        _, plan = w.plan("--onto", w.t1, expect=0)
        self.assertEqual(plan["action"], "wait")
        w.set_info("CLOSED")
        code, plan = w.plan()
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "closed"))

    def test_plan_writes_nothing(self):
        self.w.pr_commit({"other/outside.txt": "x\n"}, "feat: other")
        self.w.plan()
        self.assertFalse(self.w.state.exists())


def small_evidence(testcase):
    """The fixtures' commits are a line or two: let them count as evidence (real PRs use the real thresholds)."""
    patcher = patch.multiple(fork_pr, MIN_INCLUDE_LINES=1, MIN_EXCLUDE_LINES=1)
    patcher.start()
    testcase.addCleanup(patcher.stop)


class LegacyTests(unittest.TestCase):
    """A port made before trailers existed."""

    def setUp(self):
        small_evidence(self)
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.w = PrWorld(Path(self._dir.name), trailers=False)

    def test_a_stack_that_already_holds_the_pr_files_is_not_ported_twice(self):
        code, plan = self.w.plan()
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "legacy-overlap"))
        self.assertNotEqual(plan["action"], "port-full")

    def test_a_unique_snapshot_is_inferred_from_the_legacy_port(self):
        _, plan = self.w.plan("--seed-from", self.w.stack_port(), expect=0)
        self.assertEqual(plan["action"], "noop")
        self.assertTrue(any("inferred" in s for s in plan["ported"]["sources"]))

    def test_the_snapshot_is_inferred_from_what_the_port_contains_not_from_file_equality(self):
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c (not in the port)")
        _, plan = w.plan("--seed-from", w.stack_port(), expect=0)
        self.assertEqual((plan["action"], plan["source"]["commits"]), ("port-incremental", [p3]))
        self.assertEqual(plan["ported"]["heads"], [w.p2])
        self.assertTrue(any("inferred" in src for src in plan["ported"]["sources"]))

    def test_a_named_head_is_checked_against_the_port_not_trusted(self):
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c (not in the port)")
        seed = w.stack_port()
        code, too_late = w.plan("--seed-from", seed, "--ported-head", p3)
        self.assertEqual((code, too_late["review"][0]["kind"]), (sync.EX_BLOCKED, "ambiguous-ancestry"))
        self.assertIn("so it was not ported", " ".join(too_late["review"][0]["files"]))
        code, too_early = w.plan("--seed-from", seed, "--ported-head", w.p1)
        self.assertEqual(code, sync.EX_BLOCKED)
        self.assertIn("comes after", " ".join(too_early["review"][0]["files"]))
        _, right = w.plan("--seed-from", seed, "--ported-head", w.p2, expect=0)
        self.assertEqual(right["source"]["commits"], [p3])

    def test_evidence_that_does_not_fit_any_point_in_the_history_is_not_guessed(self):
        # a port that holds the first and third PR commits but not the second
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        git(w.repo, "checkout", "-q", "main")
        for name in ("feature/b.txt",):
            git(w.repo, "rm", "-q", name)
        commit(w.repo, {"feature/c.txt": "c1\n"}, "feat(captain): odd port with the wrong commits", "Robbie")
        w.build_stack()
        odd = [c for c in git(w.repo, "rev-list", "--reverse", f"{w.t1}..refs/stack/personal").split()
               if git(w.repo, "log", "-1", "--format=%s", c) == "feat(captain): odd port with the wrong commits"][0]
        code, plan = w.plan("--seed-from", odd)
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "ambiguous-ancestry"))

    def test_recording_the_ported_head_replaces_the_flags(self):
        w = self.w
        code = fork_pr.main(["record", "--pr", "7", "--state-dir", str(w.state), "--head", w.p2, "--note", "legacy port",
                             "--stack-subject", PORT_SUBJECT])
        self.assertEqual(code, 0)
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        _, plan = w.plan(expect=0)
        self.assertEqual((plan["action"], plan["source"]["commits"]), ("port-incremental", [p3]))
        self.assertEqual(plan["ported"]["stack_commits"], [w.stack_port()])
        # recording the same head again changes nothing, and a short id is refused
        self.assertEqual(fork_pr.main(["record", "--pr", "7", "--state-dir", str(w.state), "--head", w.p2]), 0)
        self.assertEqual(len(json.loads((w.state / "pr-7.json").read_text())["ported"]), 1)
        self.assertEqual(fork_pr.main(["record", "--pr", "7", "--state-dir", str(w.state), "--head", "abc123"]), sync.EX_USAGE)

    def test_a_subject_that_matches_nothing_is_ambiguous(self):
        w = self.w
        fork_pr.main(["record", "--pr", "7", "--state-dir", str(w.state), "--head", w.p2, "--stack-subject", "no such commit"])
        code, plan = w.plan()
        self.assertEqual((code, plan["review"][0]["kind"]), (sync.EX_BLOCKED, "ambiguous-ancestry"))


class CadenceTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.w = PrWorld(Path(self._dir.name))

    def track(self, *extra):
        return self.w.plan(*extra, command="track")[1]

    def test_the_full_plan_runs_once_per_interval_while_the_head_is_unchanged(self):
        first = self.track()
        self.assertEqual(first["action"], "noop")
        self.assertEqual(self.track()["action"], "skipped")
        self.assertEqual(self.track("--min-interval", "0")["action"], "noop")
        self.assertEqual(self.track("--force")["action"], "noop")

    def test_a_moved_head_is_planned_at_once(self):
        self.track()
        self.w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        self.assertEqual(self.track()["action"], "port-incremental")

    def test_interval_comes_from_the_flag_then_the_environment_then_a_default(self):
        ns = lambda v: type("A", (), {"min_interval": v})()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T3_FORK_SYNC_PR_INTERVAL", None)
            self.assertEqual(fork_pr.interval(ns(None)), fork_pr.DEFAULT_INTERVAL)
        with patch.dict(os.environ, {"T3_FORK_SYNC_PR_INTERVAL": "120"}):
            self.assertEqual(fork_pr.interval(ns(None)), 120)
            self.assertEqual(fork_pr.interval(ns(5)), 5)

    def test_an_elapsed_interval_replans(self):
        self.track()
        path = self.w.state / "pr-7.json"
        data = json.loads(path.read_text())
        data["last_checked_at"] = time.time() - 7200
        path.write_text(json.dumps(data))
        self.assertEqual(self.track()["action"], "noop")

    def test_a_review_is_reported_once_per_fingerprint(self):
        w = self.w
        w.pr_commit({"other/outside.txt": "x\n"}, "feat: other")
        with patch.object(sync, "notify") as notified:
            self.assertEqual(w.plan("--min-interval", "0", command="track")[0], sync.EX_BLOCKED)
            self.assertEqual(w.plan("--min-interval", "0", command="track")[0], sync.EX_BLOCKED)
            self.assertEqual(notified.call_count, 1)
            w.pr_commit({"other/more.txt": "y\n"}, "feat: more other")  # a different problem: a new report
            w.plan("--min-interval", "0", command="track")
            self.assertEqual(notified.call_count, 2)
        self.assertIn("unrelated-changes", notified.call_args.args[0].read_text())

    def test_dry_run_track_remembers_and_reports_nothing(self):
        self.w.pr_commit({"other/outside.txt": "x\n"}, "feat: other")
        with patch.object(sync, "notify") as notified:
            self.w.plan("--dry-run", command="track")
        self.assertFalse(notified.called)
        self.assertFalse((self.w.state / "pr-7.json").exists())


class SyncHookTests(unittest.TestCase):
    """`fork_sync.py run --stack --track-pr 7`."""

    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.start()

    def start(self, adapted=False):
        root = Path(self._dir.name) / f"w{int(adapted)}"
        root.mkdir(exist_ok=True)
        self.w = PrWorld(root, adapted=adapted)
        self.fork = root / "fork.git"
        git(root, "init", "-q", "--bare", str(self.fork))
        git(self.w.repo, "push", "-q", str(self.fork), "HEAD:refs/heads/main")

    def run_sync(self, *extra, expect=0):
        err = io.StringIO()
        argv = ["run", "--channel", "nightly", "--repo", str(self.w.repo), "--upstream", str(self.w.up), "--fork", str(self.fork),
                "--state-dir", str(self.w.state), "--no-gate", "--push", "--stack", "--pr-info", str(self.w.info), *extra]
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = sync.main(argv)
        self.assertEqual(code, expect, err.getvalue())
        return err.getvalue()

    def test_a_verified_merge_retires_the_port_that_would_otherwise_conflict(self):
        self.start(adapted=True)
        w = self.w
        squash = w.up_commit(w.port_files, "feat: captain (#7)")
        git(w.up, "tag", T2)
        w.set_info("MERGED", squash)
        with patch.object(sync, "notify"):
            self.run_sync(expect=sync.EX_BLOCKED)  # without tracking the stack stops on the port's conflict
        # the adaptation inside the port is only dropped once the config says upstream's version is wanted
        cfg = w.write_config(accept_upstream_paths=[{"paths": ["feature/a.txt"], "reason": "upstream's version is what the fork wants"}])
        log = self.run_sync("--track-pr", "7", "--retry", "--pr-config", cfg)
        self.assertIn("PR #7: drop", log)
        ref = f"refs/heads/sync/nightly/{T2}"
        self.assertEqual(git(self.fork, "show", f"{ref}:feature/a.txt"), "a1", "upstream's version wins once the port is retired")
        self.assertEqual(git(self.fork, "rev-list", "--parents", "-1", ref).split()[1:], [git(self.fork, "rev-parse", "main"), git(w.up, "rev-parse", T2)])
        stack = git(w.repo, "log", "--format=%s", f"{git(w.up, 'rev-parse', T2)}..refs/stack/personal").splitlines()
        self.assertNotIn(PORT_SUBJECT, stack)
        self.assertIn("feat(personal): two", stack)

    def test_a_pr_that_needs_review_is_reported_but_never_blocks_the_upstream_sync(self):
        w = self.w
        w.pr_commit({"other/outside.txt": "x\n"}, "feat: other")
        w.up_commit({"up.txt": "u\n"})
        git(w.up, "tag", T2)
        with patch.object(sync, "notify") as notified:
            self.run_sync("--track-pr", "7")
        self.assertEqual(notified.call_count, 1)
        self.assertIn("unrelated-changes", notified.call_args.args[0].read_text())
        self.assertIn(f"refs/heads/sync/nightly/{T2}", git(self.fork, "for-each-ref", "--format=%(refname)").split())

    def test_dry_run_shows_the_pr_source_selection_and_changes_nothing(self):
        w = self.w
        p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c")
        w.up_commit({"up.txt": "u\n"})
        git(w.up, "tag", T2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = sync.main(["run", "--channel", "nightly", "--repo", str(w.repo), "--upstream", str(w.up), "--fork", str(self.fork),
                              "--state-dir", str(w.state), "--no-gate", "--dry-run", "--stack", "--track-pr", "7", "--pr-info", str(w.info)])
        self.assertEqual(code, 0)
        shown = json.loads(out.getvalue())["pr_tracking"]
        self.assertEqual((shown["action"], shown["source"]["commits"]), ("port-incremental", [p3]))
        self.assertEqual(git(self.fork, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
        self.assertFalse((w.state / "pr-7.json").exists())

    def test_tracking_failures_do_not_stop_the_sync(self):
        w = self.w
        w.up_commit({"up.txt": "u\n"})
        git(w.up, "tag", T2)
        w.info.write_text("not json")
        log = self.run_sync("--track-pr", "7")
        self.assertIn("tracking unavailable", log)
        self.assertIn(f"refs/heads/sync/nightly/{T2}", git(self.fork, "for-each-ref", "--format=%(refname)").split())


if __name__ == "__main__":
    unittest.main()
