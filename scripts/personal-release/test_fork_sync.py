import contextlib
import fcntl
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fork_sync as sync

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "T3_FORK_SYNC_SKIP_RELEASE_CHECK": "1",
}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=ENV, text=True, capture_output=True, check=True).stdout.strip()


def commit(repo, name, text, message=None):
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", message or f"change {name}")
    return git(repo, "rev-parse", "HEAD")


class World:
    """An upstream with nightly tags, a bare fork remote and the local checkout that tracks both."""

    def __init__(self, root: Path):
        self.root = root
        self.upstream = root / "upstream"
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        commit(self.upstream, "app.txt", "one\ntwo\nthree\n")
        self.tag("v0.1.0-nightly.20260101.1")
        self.fork_remote = root / "fork.git"
        git(root, "clone", "-q", "--bare", str(self.upstream), str(self.fork_remote))
        self.repo = root / "repo"
        git(root, "clone", "-q", str(self.fork_remote), str(self.repo))
        git(self.repo, "remote", "add", "upstream", str(self.upstream))
        self.state = root / "state"
        self.fork_commit("personal.txt", "mine\n")

    def tag(self, name):
        git(self.upstream, "tag", name)

    def upstream_commit(self, name, text, tag=None):
        sha = commit(self.upstream, name, text)
        if tag:
            self.tag(tag)
        return sha

    def fork_commit(self, name, text):
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "reset", "-q", "--hard", "origin/main")
        sha = commit(self.repo, name, text)
        git(self.repo, "push", "-q", "origin", "main")
        return sha

    def fork_main(self):
        return git(self.fork_remote, "rev-parse", "refs/heads/main")

    def fork_refs(self):
        return git(self.fork_remote, "for-each-ref", "--format=%(refname)").split()

    def sync(self, *args, channel="nightly", expect=0):
        argv = ["run", "--channel", channel, "--repo", str(self.repo), "--upstream", str(self.upstream),
                "--fork", str(self.fork_remote), "--state-dir", str(self.state), "--no-gate", *args]
        argv.insert(0, argv.pop(0))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = sync.main(argv)
        assert code == expect, f"exit {code}, wanted {expect}: {err.getvalue()}"
        return err.getvalue()

    def load_state(self, channel="nightly"):
        return json.loads((self.state / f"{channel}.json").read_text())


class ChannelTests(unittest.TestCase):
    def test_only_the_named_channel_matches(self):
        tags = ["v0.1.19-nightly.20261230.7045", "v0.1.18", "v0.1.10-preview.20261111.4547", "android-beta-884",
                "update-feed", "desktop-preview", "v0.1.19-alpha.1"]
        for channel, expected in (("nightly", ["v0.1.19-nightly.20261230.7045"]), ("stable", ["v0.1.18"]),
                                  ("play-alpha", ["android-beta-884"])):
            pattern = sync.CHANNELS[channel]
            self.assertEqual([t for t in tags if pattern.match(t)], expected, channel)

    def test_alpha_is_rejected_with_evidence(self):
        with self.assertRaises(sync.SyncError) as caught:
            sync.channel_pattern("alpha")
        self.assertEqual(caught.exception.code, sync.EX_USAGE)
        self.assertIn("play-alpha", str(caught.exception))

    def test_ordering_is_by_version_not_by_text(self):
        names = ["v0.1.19-nightly.20261230.7045", "v0.1.9-nightly.20261201.100", "v0.1.19-nightly.20261229.6992",
                 "v0.1.19-nightly.20261230.999"]
        ordered = sorted(names, key=lambda n: sync.tag_key("nightly", n))
        self.assertEqual(ordered[0], "v0.1.9-nightly.20261201.100")
        self.assertEqual(ordered[-1], "v0.1.19-nightly.20261230.7045")
        self.assertLess(sync.tag_key("play-alpha", "android-beta-93"), sync.tag_key("play-alpha", "android-beta-884"))


class RunTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.world = World(Path(self._dir.name))

    def test_empty_channel_is_an_error_not_a_noop(self):
        self.world.sync(channel="stable", expect=sync.EX_EMPTY)

    def test_tag_already_in_fork_is_a_noop(self):
        before = self.world.fork_refs()
        self.world.sync("--push")
        self.assertEqual(self.world.fork_refs(), before)
        self.assertEqual(self.world.load_state()["handled"]["v0.1.0-nightly.20260101.1"]["status"], "current")

    def test_new_tag_publishes_a_merge_candidate_once_and_leaves_main(self):
        main_before = self.world.fork_main()
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        self.world.sync("--push")
        ref = "refs/heads/sync/nightly/v0.1.0-nightly.20260102.2"
        self.assertIn(ref, self.world.fork_refs())
        self.assertEqual(self.world.fork_main(), main_before, "run must never move main")
        candidate = git(self.world.fork_remote, "rev-parse", ref)
        parents = git(self.world.fork_remote, "rev-list", "--parents", "-1", candidate).split()[1:]
        self.assertEqual(len(parents), 2, "candidate is a merge that keeps fork history")
        # idempotent: a second run does nothing, publishes nothing, and does not even clone
        with patch.object(sync, "clone_work", side_effect=AssertionError("cloned on a no-op")):
            log = self.world.sync("--push")
        self.assertIn("nothing to do", log)
        self.assertEqual(git(self.world.fork_remote, "rev-parse", ref), candidate)

    def test_catch_up_integrates_only_the_newest_and_supersedes_the_rest(self):
        self.world.upstream_commit("a.txt", "a\n", tag="v0.1.0-nightly.20260102.2")
        self.world.upstream_commit("b.txt", "b\n", tag="v0.1.0-nightly.20260103.3")
        self.world.upstream_commit("c.txt", "c\n", tag="v0.1.0-nightly.20260104.4")
        self.world.sync("--push")
        refs = [r for r in self.world.fork_refs() if r.startswith("refs/heads/sync/")]
        self.assertEqual(refs, ["refs/heads/sync/nightly/v0.1.0-nightly.20260104.4"])
        handled = self.world.load_state()["handled"]
        self.assertEqual(handled["v0.1.0-nightly.20260102.2"]["status"], "superseded")
        self.assertEqual(handled["v0.1.0-nightly.20260103.3"]["by"], "v0.1.0-nightly.20260104.4")
        self.assertEqual(handled["v0.1.0-nightly.20260104.4"]["status"], "published")

    def test_dry_run_changes_nothing(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        before = self.world.fork_refs()
        self.world.sync("--dry-run", "--push")
        self.assertEqual(self.world.fork_refs(), before)
        self.assertFalse((self.world.state / "nightly.json").exists())

    def test_conflict_is_reported_once_and_blocks_quietly(self):
        self.world.fork_commit("app.txt", "one\nmine\nthree\n")
        self.world.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag="v0.1.0-nightly.20260102.2")
        reported = []
        with patch.dict(os.environ, {"T3_FORK_SYNC_REPORT_CMD": "/bin/true"}), \
                patch.object(sync, "notify", side_effect=reported.append):
            self.world.sync("--push", expect=sync.EX_BLOCKED)
            self.world.sync("--push", expect=sync.EX_BLOCKED)
        self.assertEqual(len(reported), 1, "the same conflict must not page twice")
        self.assertIn("`app.txt`", reported[0].read_text())
        self.assertEqual([r for r in self.world.fork_refs() if "sync/" in r], [])
        self.assertEqual(self.world.load_state()["blocked"]["kind"], "conflict")

    def test_changed_main_or_retry_rechecks_a_blocked_tag(self):
        self.world.fork_commit("app.txt", "one\nmine\nthree\n")
        self.world.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag="v0.1.0-nightly.20260102.2")
        with patch.object(sync, "notify"):
            self.world.sync("--push", expect=sync.EX_BLOCKED)
            # the fork resolves the conflict by merging the tag itself: the tag is then in main
            git(self.world.repo, "fetch", "-q", "upstream", "tag", "v0.1.0-nightly.20260102.2")
            subprocess.run(["git", "merge", "-q", "-s", "ours", "v0.1.0-nightly.20260102.2", "-m", "resolve"],
                           cwd=self.world.repo, env=ENV, check=True)
            git(self.world.repo, "push", "-q", "origin", "main")
            self.world.sync("--push")
        state = self.world.load_state()
        self.assertIsNone(state["blocked"])
        self.assertEqual(state["handled"]["v0.1.0-nightly.20260102.2"]["status"], "current")

    def test_failed_gate_blocks_without_publishing(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        argv = ["run", "--channel", "nightly", "--repo", str(self.world.repo), "--upstream", str(self.world.upstream),
                "--fork", str(self.world.fork_remote), "--state-dir", str(self.world.state), "--push"]
        with patch.dict(os.environ, {"T3_FORK_SYNC_GATE_CMD": "echo typecheck exploded; exit 1"}), \
                patch.object(sync, "notify") as notified, \
                contextlib.redirect_stderr(io.StringIO()):
            code = sync.main(argv)
        self.assertEqual(code, sync.EX_BLOCKED)
        self.assertEqual([r for r in self.world.fork_refs() if "sync/" in r], [])
        self.assertIn("typecheck exploded", notified.call_args.args[0].read_text())

    def test_passing_gate_receives_the_upstream_commit(self):
        sha = self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        argv = ["run", "--channel", "nightly", "--repo", str(self.world.repo), "--upstream", str(self.world.upstream),
                "--fork", str(self.world.fork_remote), "--state-dir", str(self.world.state), "--push"]
        out = self.world.root / "gate-arg"
        with patch.dict(os.environ, {"T3_FORK_SYNC_GATE_CMD": f'test -f up.txt && test -f personal.txt && echo "$1" > {out}'}), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(sync.main(argv), 0)
        self.assertEqual(out.read_text().strip(), sha)

    def test_moved_tag_is_refused(self):
        self.world.upstream_commit("a.txt", "a\n", tag="v0.1.0-nightly.20260102.2")
        self.world.sync("--push")
        git(self.world.upstream, "tag", "-f", "v0.1.0-nightly.20260102.2", self.world.upstream_commit("b.txt", "b\n"))
        self.world.upstream_commit("c.txt", "c\n", tag="v0.1.0-nightly.20260103.3")
        self.world.sync("--push", expect=sync.EX_MOVED)
        self.assertEqual([r for r in self.world.fork_refs() if r.endswith("20260103.3")], [])

    def test_existing_candidate_ref_is_never_overwritten(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        ref = "refs/heads/sync/nightly/v0.1.0-nightly.20260102.2"
        git(self.world.fork_remote, "update-ref", ref, self.world.fork_main())
        self.world.sync("--push", expect=sync.EX_ERROR)
        self.assertEqual(git(self.world.fork_remote, "rev-parse", ref), self.world.fork_main())

    def test_concurrent_run_exits_busy(self):
        self.world.state.mkdir()
        with open(self.world.state / "sync.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.world.sync(expect=sync.EX_BUSY)

    def test_unreachable_upstream_changes_nothing(self):
        before = self.world.fork_refs()
        argv = ["run", "--channel", "nightly", "--repo", str(self.world.repo), "--upstream", "/nonexistent/upstream",
                "--fork", str(self.world.fork_remote), "--state-dir", str(self.world.state), "--push"]
        with patch.object(sync.time, "sleep"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(sync.main(argv), sync.EX_ERROR)
        self.assertEqual(self.world.fork_refs(), before)
        self.assertFalse((self.world.state / "nightly.json").exists())

    def test_retry_after_a_transient_network_failure(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        real = sync.git
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            if args and args[0] == "ls-remote" and calls["n"] < 2:
                calls["n"] += 1
                raise sync.SyncError(sync.EX_ERROR, "connection reset")
            return real(*args, **kwargs)

        with patch.object(sync, "git", flaky), patch.object(sync.time, "sleep"):
            self.world.sync("--push")
        self.assertIn("refs/heads/sync/nightly/v0.1.0-nightly.20260102.2", self.world.fork_refs())

    def test_rebase_is_reported_equivalent_when_resolutions_are_not_involved(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        self.world.sync("--push")
        state = self.world.load_state()["handled"]["v0.1.0-nightly.20260102.2"]
        self.assertEqual(state["rebase"], "equivalent")
        self.assertIn("refs/heads/sync-rebased/nightly/v0.1.0-nightly.20260102.2", self.world.fork_refs())

    def test_rebase_that_loses_a_merge_resolution_is_not_published(self):
        # Fork conflicts with upstream once, resolves it in a merge; a later upstream change touching the
        # same lines makes a commit-by-commit replay conflict again while the real merge stays clean.
        w = self.world
        w.fork_commit("app.txt", "one\nmine\nthree\n")
        w.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag="v0.1.0-nightly.20260102.2")
        git(w.repo, "fetch", "-q", "upstream", "tag", "v0.1.0-nightly.20260102.2")
        subprocess.run(["git", "merge", "-q", "--no-commit", "v0.1.0-nightly.20260102.2"], cwd=w.repo, env=ENV)
        (w.repo / "app.txt").write_text("one\nmine and theirs\nthree\n")
        git(w.repo, "add", "app.txt")
        git(w.repo, "commit", "-qm", "merge upstream 2 (resolved)")
        git(w.repo, "push", "-q", "origin", "main")
        w.upstream_commit("other.txt", "x\n", tag="v0.1.0-nightly.20260103.3")
        w.sync("--push")
        state = w.load_state()["handled"]["v0.1.0-nightly.20260103.3"]
        self.assertEqual(state["rebase"], "conflict")
        self.assertIn("refs/heads/sync/nightly/v0.1.0-nightly.20260103.3", w.fork_refs())
        self.assertNotIn("refs/heads/sync-rebased/nightly/v0.1.0-nightly.20260103.3", w.fork_refs())

    def build_script(self, exit_code):
        log = self.world.root / "builds.log"
        script = self.world.root / "build.sh"
        script.write_text(f'#!/bin/bash\necho "$T3_PERSONAL_UPSTREAM_TAG" >> {log}\nexit {exit_code}\n')
        return script, log

    def test_build_runs_once_per_tag_and_is_retried_after_a_failure(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        failing, log = self.build_script(1)
        with patch.dict(os.environ, {"T3_FORK_SYNC_BUILD_SCRIPT": str(failing)}):
            self.world.sync("--push", "--build", expect=1)
        self.assertFalse(self.world.load_state()["handled"]["v0.1.0-nightly.20260102.2"].get("built"))
        working, log = self.build_script(0)
        with patch.dict(os.environ, {"T3_FORK_SYNC_BUILD_SCRIPT": str(working)}):
            self.world.sync("--push", "--build")  # retried without re-integrating or re-publishing
            self.world.sync("--push", "--build")  # built: nothing left to do
            self.world.sync("--push", "--build")
        # one failed attempt, one successful retry, and no third start once it is built
        self.assertEqual(log.read_text().split(), ["v0.1.0-nightly.20260102.2"] * 2)
        self.assertTrue(self.world.load_state()["handled"]["v0.1.0-nightly.20260102.2"]["built"])

    def test_build_is_not_started_for_a_blocked_tag(self):
        self.world.fork_commit("app.txt", "one\nmine\nthree\n")
        self.world.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag="v0.1.0-nightly.20260102.2")
        script, log = self.build_script(0)
        with patch.dict(os.environ, {"T3_FORK_SYNC_BUILD_SCRIPT": str(script)}), patch.object(sync, "notify"):
            self.world.sync("--push", "--build", expect=sync.EX_BLOCKED)
        self.assertFalse(log.exists())

    def test_build_of_a_tag_already_in_main(self):
        script, log = self.build_script(0)
        with patch.dict(os.environ, {"T3_FORK_SYNC_BUILD_SCRIPT": str(script)}):
            self.world.sync("--build")
            self.world.sync("--build")
        self.assertEqual(log.read_text().split(), ["v0.1.0-nightly.20260101.1"])

    def test_promote_only_fast_forwards(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        self.world.sync("--push")
        candidate = git(self.world.fork_remote, "rev-parse", "refs/heads/sync/nightly/v0.1.0-nightly.20260102.2")
        argv = ["promote", "--channel", "nightly", "--tag", "v0.1.0-nightly.20260102.2", "--repo", str(self.world.repo),
                "--upstream", str(self.world.upstream), "--fork", str(self.world.fork_remote), "--state-dir", str(self.world.state)]
        with contextlib.redirect_stderr(io.StringIO()):
            # main moves under the candidate: refuse, change nothing
            moved = self.world.fork_commit("late.txt", "late\n")
            self.assertEqual(sync.main(argv), sync.EX_BLOCKED)
            self.assertEqual(self.world.fork_main(), moved)

    def test_promote_advances_main_when_it_is_a_fast_forward(self):
        self.world.upstream_commit("up.txt", "new\n", tag="v0.1.0-nightly.20260102.2")
        self.world.sync("--push")
        candidate = git(self.world.fork_remote, "rev-parse", "refs/heads/sync/nightly/v0.1.0-nightly.20260102.2")
        argv = ["promote", "--channel", "nightly", "--tag", "v0.1.0-nightly.20260102.2", "--repo", str(self.world.repo),
                "--upstream", str(self.world.upstream), "--fork", str(self.world.fork_remote), "--state-dir", str(self.world.state)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(sync.main(argv), 0)
        self.assertEqual(self.world.fork_main(), candidate)
        # and the next scheduled run is quiet
        self.world.sync("--push")
        self.assertEqual(self.world.load_state()["handled"]["v0.1.0-nightly.20260102.2"]["status"], "current")


if __name__ == "__main__":
    unittest.main()
