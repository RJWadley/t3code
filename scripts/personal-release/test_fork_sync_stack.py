import contextlib
import io
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fork_stack
import fork_sync as sync
from test_fork_sync import ENV, World, commit, git

T1 = "v0.1.0-nightly.20260101.1"
T2, T3 = "v0.1.0-nightly.20260102.2", "v0.1.0-nightly.20260103.3"


def quiet(call, *args):
    with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
        code = call(list(args))
    return code, err.getvalue()


class StackSyncTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.w = World(Path(self._dir.name))
        self.t1 = git(self.w.upstream, "rev-parse", T1)
        git(self.w.repo, "fetch", "-q", "upstream", "tag", T1)
        code, err = quiet(fork_stack.main, "build", "--repo", str(self.w.repo), "--base", self.t1, "--tip", "origin/main")
        assert code == 0, err
        self.seen = set()

    def stack(self, args_extra=()):
        return git(self.w.repo, "rev-parse", fork_stack.STACK_REF)

    def remember_stack(self, base):
        self.seen |= set(git(self.w.repo, "rev-list", "--no-merges", f"{base}..{fork_stack.STACK_REF}").split())

    def promote(self, tag):
        code, err = quiet(sync.main, "promote", "--channel", "nightly", "--tag", tag, "--repo", str(self.w.repo),
                          "--upstream", str(self.w.upstream), "--fork", str(self.w.fork_remote), "--state-dir", str(self.w.state))
        self.assertEqual(code, 0, err)

    def leaked(self):
        return [c for c in self.seen if subprocess.run(["git", "cat-file", "-e", c], cwd=self.w.fork_remote, env=ENV).returncode == 0]

    def candidate(self, tag):
        return git(self.w.fork_remote, "rev-parse", f"refs/heads/sync/nightly/{tag}")

    def parents(self, commit_id):
        return git(self.w.fork_remote, "rev-list", "--parents", "-1", commit_id).split()[1:]

    def test_two_syncs_publish_only_joins_and_keep_user_changes(self):
        w = self.w
        main0 = w.fork_main()
        t2 = w.upstream_commit("up.txt", "two\n", tag=T2)
        w.sync("--stack", "--push")
        self.remember_stack(t2)
        self.assertEqual(self.parents(self.candidate(T2)), [main0, t2], "join = (previous main, exact upstream target)")
        self.assertEqual(w.fork_main(), main0, "run never moves main")
        self.promote(T2)
        j1 = w.fork_main()

        user = w.fork_commit("user.txt", "typed straight into main\n")
        t3 = w.upstream_commit("more.txt", "three\n", tag=T3)
        w.sync("--stack", "--push")
        self.remember_stack(t3)
        self.assertEqual(self.parents(self.candidate(T3)), [user, t3])
        before = w.fork_refs()
        w.sync("--stack", "--push", "--retry")  # same inputs again: same candidate, nothing new published
        self.assertEqual(w.fork_refs(), before)
        self.assertEqual(self.candidate(T3), git(w.fork_remote, "rev-parse", f"refs/heads/sync/nightly/{T3}"))
        self.promote(T3)

        self.assertGreaterEqual(len(self.seen), 3, "the test must have seen stack commits from both syncs")
        self.assertEqual(self.leaked(), [], "no rewritten stack commit may exist in the public repository")
        public = set(git(w.fork_remote, "rev-list", "main").split())
        self.assertFalse(self.seen & public)
        files = git(w.fork_remote, "ls-tree", "-r", "--name-only", "main").split()
        self.assertTrue({"personal.txt", "user.txt", "up.txt", "more.txt"} <= set(files))
        self.assertEqual(git(w.fork_remote, "rev-parse", "main^{tree}"), git(w.repo, "rev-parse", f"{fork_stack.STACK_REF}^{{tree}}"))
        # one candidate ref per upstream tag, and the user's commit sits in the stack exactly once
        self.assertEqual(sorted(r for r in w.fork_refs() if "/sync/" in r or r.startswith("refs/heads/sync")),
                         [f"refs/heads/sync/nightly/{T2}", f"refs/heads/sync/nightly/{T3}"])
        subjects = git(w.repo, "log", "--format=%s", f"{t3}..{fork_stack.STACK_REF}").splitlines()
        self.assertEqual(subjects.count("change user.txt"), 1)
        # and the next poll is quiet
        before = w.fork_refs()
        w.sync("--stack", "--push")
        self.assertEqual(w.fork_refs(), before)
        self.assertEqual(w.load_state()["handled"][T3]["status"], "current")
        self.assertNotEqual(j1, w.fork_main())

    def test_conflict_is_reported_then_a_port_resolves_it_as_a_regular_commit(self):
        w = self.w
        w.fork_commit("app.txt", "one\nmine\nthree\n")
        git(w.repo, "fetch", "-q", "origin")
        code, err = quiet(fork_stack.main, "build", "--repo", str(w.repo), "--base", self.t1, "--tip", "origin/main", "--replace")
        self.assertEqual(code, 0, err)
        t2 = w.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag=T2)
        stack_before = self.stack()
        reports = []
        with patch.object(sync, "notify", side_effect=reports.append):
            w.sync("--stack", "--push", expect=sync.EX_BLOCKED)
        body = reports[0].read_text()
        self.assertIn("stack replay conflict", body)
        self.assertIn("`app.txt`", body)
        self.assertIn("--port OLD=NEW", body)
        self.assertEqual(self.stack(), stack_before, "a blocked sync leaves the local stack alone")
        self.assertEqual([r for r in w.fork_refs() if "sync/" in r], [])

        git(w.repo, "fetch", "-q", "upstream", "tag", T2)
        git(w.repo, "checkout", "-q", "-b", "port", t2)
        port = commit(w.repo, "app.txt", "one\ntheirs and mine\nthree\n", "feat(app): mine, ported to the new upstream")
        git(w.repo, "checkout", "-q", "main")
        old = [c for c in git(w.repo, "rev-list", "--reverse", f"{self.t1}..{fork_stack.STACK_REF}").split()
               if git(w.repo, "log", "-1", "--format=%s", c) == "change app.txt"][0]
        w.sync("--stack", "--push", "--retry", "--port", f"{old}={port}")
        self.assertEqual(self.parents(self.candidate(T2)), [w.fork_main(), t2])
        self.promote(T2)
        self.assertEqual(git(w.fork_remote, "show", "main:app.txt"), "one\ntheirs and mine\nthree")
        self.remember_stack(t2)
        self.assertEqual(self.leaked(), [])
        # the port is now an ordinary stack commit: a later sync needs no flags at all
        t3 = w.upstream_commit("more.txt", "three\n", tag=T3)
        w.sync("--stack", "--push")
        self.assertEqual(self.parents(self.candidate(T3)), [w.fork_main(), t3])
        subjects = git(w.repo, "log", "--format=%s", f"{t3}..{fork_stack.STACK_REF}").splitlines()
        self.assertIn("feat(app): mine, ported to the new upstream", subjects)
        self.assertNotIn("change app.txt", subjects)

    def test_a_port_that_touches_unrelated_files_is_refused_and_reported(self):
        w = self.w
        w.fork_commit("app.txt", "one\nmine\nthree\n")
        git(w.repo, "fetch", "-q", "origin")
        quiet(fork_stack.main, "build", "--repo", str(w.repo), "--base", self.t1, "--tip", "origin/main", "--replace")
        t2 = w.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag=T2)
        git(w.repo, "fetch", "-q", "upstream", "tag", T2)
        git(w.repo, "checkout", "-q", "-b", "port", t2)
        (w.repo / "stowaway.txt").write_text("x\n")
        git(w.repo, "add", "stowaway.txt")
        port = commit(w.repo, "app.txt", "one\nboth\nthree\n", "feat(app): sneaky port")
        git(w.repo, "checkout", "-q", "main")
        old = [c for c in git(w.repo, "rev-list", "--reverse", f"{self.t1}..{fork_stack.STACK_REF}").split()
               if git(w.repo, "log", "-1", "--format=%s", c) == "change app.txt"][0]
        with patch.object(sync, "notify") as notified:
            w.sync("--stack", "--push", "--port", f"{old}={port}", expect=sync.EX_BLOCKED)
        self.assertIn("outside its conflicts", notified.call_args.args[0].read_text())
        self.assertEqual([r for r in w.fork_refs() if "sync/" in r], [])

    def test_stack_mode_needs_a_stack(self):
        git(self.w.repo, "update-ref", "-d", fork_stack.STACK_REF)
        self.w.upstream_commit("up.txt", "two\n", tag=T2)
        self.w.sync("--stack", "--push", expect=sync.EX_ERROR)

    def test_stack_build_is_handed_the_local_candidate_not_main_and_needs_no_push(self):
        t2 = self.w.upstream_commit("up.txt", "two\n", tag=T2)
        log = self.w.root / "env.log"
        script = self.w.root / "build.sh"
        script.write_text(f'#!/bin/bash\necho "$T3_PERSONAL_UPSTREAM_TAG $T3_PERSONAL_CANDIDATE $(basename "$T3_PERSONAL_RELEASE_CONTEXT")" >> {log}\n'
                          f'exit 1\n')  # a failing build: the point here is only what it is handed
        with patch.dict(os.environ, {"T3_FORK_SYNC_BUILD_SCRIPT": str(script)}):
            self.w.sync("--stack", "--build", expect=1)  # note: no --push
        tag, candidate, context = log.read_text().split()
        self.assertEqual((tag, context), (T2, f"{T2}.json"))
        self.assertEqual(git(self.w.repo, "rev-parse", f"refs/stack/candidates/{T2}"), candidate)
        self.assertEqual(git(self.w.repo, "rev-list", "--parents", "-n", "1", candidate).split()[1:], [self.w.fork_main(), t2])
        self.assertEqual([r for r in self.w.fork_refs() if "sync/" in r], [], "a build does not publish the candidate")

    def test_plain_mode_is_untouched_by_the_stack_option_existing(self):
        self.w.upstream_commit("up.txt", "two\n", tag=T2)
        self.w.sync("--push")
        state = self.w.load_state()["handled"][T2]
        self.assertTrue(state["rebase"] in ("equivalent", "conflict", "diverges"))


if __name__ == "__main__":
    unittest.main()
