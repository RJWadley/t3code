import contextlib
import io
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import fork_stack as stack

BASE_ENV = {**os.environ, "GIT_COMMITTER_NAME": "Cee", "GIT_COMMITTER_EMAIL": "cee@example.com"}


def git(cwd, *args, env=None, check=True):
    proc = subprocess.run(["git", *args], cwd=cwd, env={**BASE_ENV, **(env or {})}, text=True, capture_output=True)
    if check and proc.returncode:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


def commit(repo, files, message, author="Ann", date="2026-01-02T03:04:05+00:00"):
    for name, text in files.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(repo, "add", name)
    env = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": f"{author.lower()}@example.com", "GIT_AUTHOR_DATE": date,
           "GIT_COMMITTER_DATE": date}
    git(repo, "commit", "-qm", message, env=env)
    return git(repo, "rev-parse", "HEAD")


def run(repo, *args, expect=0):
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()) as out:
        code = stack.main([args[0], "--repo", str(repo), *args[1:]])
    assert code == expect, f"exit {code}, wanted {expect}: {err.getvalue()}"
    return out.getvalue().strip(), err.getvalue()


class StackTests(unittest.TestCase):
    """History: upstream U0; fork commits F1 (edits a line), F2 (own file). Upstream U1 edits F1's line, so the
    fork merges it with a hand resolution (M). The stack must reproduce M's tree on top of U1."""

    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.repo = Path(self._dir.name)
        git(self.repo, "init", "-q", "-b", "main")
        self.u0 = commit(self.repo, {"app.txt": "a\nb\nc\n", "other.txt": "x\ny\nz\n"}, "upstream: start", "Up")
        git(self.repo, "branch", "upstream")
        self.f1 = commit(self.repo, {"app.txt": "a\nmine\nc\n"}, "feat(app): mine", "Ann", "2026-01-03T00:00:00+00:00")
        self.f2 = commit(self.repo, {"personal.txt": "p\n"}, "feat(personal): file", "Bob", "2026-01-04T00:00:00+00:00")
        git(self.repo, "checkout", "-q", "upstream")
        self.u1 = commit(self.repo, {"app.txt": "a\ntheirs\nc\n"}, "upstream: change b", "Up", "2026-01-05T00:00:00+00:00")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "upstream", check=False)
        (self.repo / "app.txt").write_text("a\nmine+theirs\nc\n")
        git(self.repo, "add", "app.txt")
        git(self.repo, "commit", "-qm", "merge upstream (resolved)")
        self.main = git(self.repo, "rev-parse", "HEAD")
        self.head_before = git(self.repo, "rev-parse", "HEAD")
        self.branches_before = git(self.repo, "for-each-ref", "refs/heads", "refs/tags", "refs/remotes")

    def build(self):
        return run(self.repo, "build", "--base", self.u1, "--tip", self.main)

    def stack_tip(self):
        return git(self.repo, "rev-parse", stack.STACK_REF)

    def upstream_commit(self, files, message):
        git(self.repo, "checkout", "-q", "upstream")
        sha = commit(self.repo, files, message, "Up", "2026-01-06T00:00:00+00:00")
        git(self.repo, "checkout", "-q", "main")
        return sha

    def test_build_is_linear_and_lands_on_the_merged_tree(self):
        self.build()
        tip = self.stack_tip()
        self.assertEqual(git(self.repo, "rev-parse", f"{tip}^{{tree}}"), git(self.repo, "rev-parse", f"{self.main}^{{tree}}"))
        self.assertEqual(git(self.repo, "rev-list", "--merges", "--count", f"{self.u1}..{tip}"), "0")
        self.assertEqual(git(self.repo, "rev-list", "--count", f"{self.u1}..{tip}"), "2")
        self.assertEqual(git(self.repo, "merge-base", tip, self.u1), self.u1)

    def test_attribution_and_messages_are_kept(self):
        self.build()
        commits = git(self.repo, "rev-list", "--reverse", f"{self.u1}..{stack.STACK_REF}").split()
        fmt = "%an|%ae|%aI|%cn|%ce|%cI|%B"
        originals = [self.f1, self.f2]
        for new, old in zip(commits, originals):
            self.assertEqual(git(self.repo, "log", "-1", f"--format={fmt}", new), git(self.repo, "log", "-1", f"--format={fmt}", old))

    def test_build_is_deterministic_and_replace_is_explicit(self):
        self.build()
        first = self.stack_tip()
        run(self.repo, "build", "--base", self.u1, "--tip", self.main, "--replace")
        self.assertEqual(self.stack_tip(), first)

    def test_build_never_touches_branches_tags_head_or_worktree(self):
        self.build()
        self.assertEqual(git(self.repo, "for-each-ref", "refs/heads", "refs/tags", "refs/remotes"), self.branches_before)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head_before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(sorted(l.split()[2] for l in git(self.repo, "for-each-ref", "refs/stack").splitlines()),
                         [stack.STACK_REF, stack.SYNCED_REF])

    def test_a_resolved_commit_carries_only_its_own_change_not_later_commits(self):
        # F3 changes the same file as F1 later on. F1 conflicts with upstream and was resolved in the merge;
        # the resolved file in the final tree also holds F3's change, which must stay in F3.
        git(self.repo, "checkout", "-q", "main")
        commit(self.repo, {"app.txt": "a\nmine+theirs\nc\nlater\n"}, "feat(app): later change to the same file", "Eve", "2026-01-08T00:00:00+00:00")
        main = git(self.repo, "rev-parse", "HEAD")
        run(self.repo, "build", "--base", self.u1, "--tip", main)
        first, last = git(self.repo, "rev-list", "--reverse", f"{self.u1}..{stack.STACK_REF}").split()[0::2]
        self.assertEqual(git(self.repo, "show", f"{first}:app.txt"), "a\nmine+theirs\nc")
        self.assertEqual(git(self.repo, "show", f"{last}:app.txt"), "a\nmine+theirs\nc\nlater")
        self.assertEqual(git(self.repo, "rev-parse", f"{stack.STACK_REF}^{{tree}}"), git(self.repo, "rev-parse", f"{main}^{{tree}}"))

    def test_a_change_the_base_already_has_is_dropped_not_duplicated(self):
        git(self.repo, "checkout", "-q", "upstream")
        commit(self.repo, {"personal.txt": "p\n"}, "upstream adopts the same file", "Up", "2026-01-06T00:00:00+00:00")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "upstream", "-m", "merge 2")
        main = git(self.repo, "rev-parse", "HEAD")
        run(self.repo, "build", "--base", "upstream", "--tip", main)
        self.assertEqual(git(self.repo, "rev-list", "--count", f"upstream..{stack.STACK_REF}"), "1")

    def test_advance_over_a_clean_upstream_change(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", self.main)
        tip = self.stack_tip()
        merged = git(self.repo, "merge-tree", "--write-tree", self.main, u2)
        self.assertEqual(git(self.repo, "rev-parse", f"{tip}^{{tree}}"), merged)
        self.assertEqual(git(self.repo, "merge-base", tip, u2), u2)
        self.assertEqual(git(self.repo, "rev-list", "--count", f"{u2}..{tip}"), "2")

    def test_advance_stops_cleanly_on_a_conflict_without_a_reference(self):
        self.build()
        before = self.stack_tip()
        u2 = self.upstream_commit({"app.txt": "a\nrewritten\nc\n"}, "upstream: rewrites the resolved line")
        _, err = run(self.repo, "advance", "--onto", u2, expect=stack.EX_CONFLICT)
        self.assertIn("feat(app): mine", err)
        self.assertEqual(self.stack_tip(), before, "a failed advance must not move the stack")

    def test_advance_with_a_human_resolved_reference_reaches_exactly_that_tree(self):
        self.build()
        u2 = self.upstream_commit({"app.txt": "a\nrewritten\nc\n"}, "upstream: rewrites the resolved line")
        # a person resolves the conflict once, as a merge somewhere else
        git(self.repo, "checkout", "-q", "-b", "resolution", self.main)
        git(self.repo, "merge", "-q", u2, check=False)
        (self.repo / "app.txt").write_text("a\nrewritten and mine\nc\n")
        git(self.repo, "add", "app.txt")
        git(self.repo, "commit", "-qm", "resolve")
        resolved = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        run(self.repo, "advance", "--onto", u2, "--reference", resolved)
        tip = self.stack_tip()
        self.assertEqual(git(self.repo, "rev-parse", f"{tip}^{{tree}}"), git(self.repo, "rev-parse", f"{resolved}^{{tree}}"))
        self.assertEqual(git(self.repo, "rev-list", "--merges", "--count", f"{u2}..{tip}"), "0")

    def test_a_wrong_reference_is_refused_or_reconciled_visibly(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        git(self.repo, "checkout", "-q", "-b", "odd", u2)
        odd = commit(self.repo, {"surprise.txt": "s\n"}, "unrelated", "Up")
        git(self.repo, "checkout", "-q", "main")
        before = self.stack_tip()
        run(self.repo, "advance", "--onto", u2, "--reference", odd, expect=stack.EX_DIVERGED)
        self.assertEqual(self.stack_tip(), before)
        run(self.repo, "advance", "--onto", u2, "--reference", odd, "--reconcile")
        self.assertIn("reconcile", git(self.repo, "log", "-1", "--format=%s", stack.STACK_REF))

    def stack_ids(self):
        return git(self.repo, "rev-list", "--reverse", "--no-merges", f"{git(self.repo, 'rev-parse', 'upstream')}..{stack.STACK_REF}").split()

    def public_closure(self, join):
        return set(git(self.repo, "rev-list", join).split())

    def test_commits_pushed_to_main_meanwhile_are_absorbed_once_and_join_fast_forwards(self):
        self.build()
        git(self.repo, "checkout", "-q", "main")
        user = commit(self.repo, {"user.txt": "added on main by hand\n"}, "fix(user): landed directly", "Dee", "2026-01-07T00:00:00+00:00")
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        # join is refused while main holds something the stack lacks
        run(self.repo, "join", "--main", "main", "--target", u2, expect=stack.EX_ERROR)
        run(self.repo, "advance", "--onto", u2, "--main", "main")
        tip = self.stack_tip()
        subjects = git(self.repo, "log", "--format=%s", f"{u2}..{tip}").splitlines()
        self.assertEqual(subjects[0], "fix(user): landed directly")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an", tip), "Dee")
        join, _ = run(self.repo, "join", "--main", "main", "--target", u2)
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", join).split()[1:], [user, u2])
        self.assertEqual(git(self.repo, "rev-parse", f"{join}^{{tree}}"), git(self.repo, "rev-parse", f"{tip}^{{tree}}"))
        git(self.repo, "merge", "-q", "--ff-only", join)
        # a second advance neither re-absorbs anything nor re-publishes anything
        u3 = self.upstream_commit({"other.txt": "x\nY\nZ\n"}, "upstream: more")
        run(self.repo, "advance", "--onto", u3, "--main", "main")
        self.assertEqual(git(self.repo, "rev-list", "--count", f"{u3}..{stack.STACK_REF}"), "3")
        self.assertEqual(git(self.repo, "log", "--format=%s", f"{u3}..{stack.STACK_REF}").splitlines().count("fix(user): landed directly"), 1)

    def test_a_candidate_a_person_integrated_into_main_by_hand_is_the_synced_commit_not_new_work(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", "main")
        synced_before = git(self.repo, "rev-parse", stack.SYNCED_REF)
        # the same upstream tag merged into main by hand: its tree is exactly the stack's
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge: integrate upstream u2", u2)
        integrated = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(git(self.repo, "rev-parse", f"{integrated}^{{tree}}"), git(self.repo, "rev-parse", f"{self.stack_tip()}^{{tree}}"))
        user = commit(self.repo, {"user.txt": "landed after the integration\n"}, "fix(user): after", "Dee", "2026-01-07T00:00:00+00:00")
        # upstream edits the very line the integration brought in. Against the stale synced ref that is a conflict in a file the
        # stack already carries; against the integrated commit it is a clean advance.
        u3 = self.upstream_commit({"other.txt": "x\nY2\nz\n"}, "upstream: the same line again")
        self.assertEqual(git(self.repo, "rev-parse", stack.SYNCED_REF), synced_before, "the recorded ref itself is not rewritten here")
        # the reference the cadence's recorded resolutions are matched against is computed the same way
        _, conflicted, clean = stack.stacked_reference(self.repo, self.stack_tip(), synced_before, "main", u3)
        self.assertEqual((clean, conflicted), (True, []))
        _, err = run(self.repo, "advance", "--onto", u3, "--main", "main")
        self.assertIn("verification: exact", err, "a stale synced ref would make this 'partial': a conflict in a file the stack carries")
        tip = self.stack_tip()
        self.assertEqual(git(self.repo, "rev-parse", f"{tip}^{{tree}}"), git(self.repo, "merge-tree", "--write-tree", "main", u3))
        subjects = git(self.repo, "log", "--format=%s", f"{u3}..{tip}").splitlines()
        self.assertEqual(subjects.count("fix(user): after"), 1, "only what came after the integration is absorbed, once")

    def test_a_synced_ref_that_main_already_equals_is_left_alone(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", "main")
        tip = self.stack_tip()
        self.assertEqual(stack.equivalent_synced(self.repo, tip, git(self.repo, "rev-parse", stack.SYNCED_REF), "main"), git(self.repo, "rev-parse", stack.SYNCED_REF))

    def test_two_advances_never_make_a_stack_commit_a_public_ancestor(self):
        self.build()
        seen_stack_ids = set(self.stack_ids())
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", "main")
        seen_stack_ids |= set(self.stack_ids_on(u2))
        join1, _ = run(self.repo, "join", "--main", "main", "--target", u2)
        git(self.repo, "merge", "-q", "--ff-only", join1)
        user = commit(self.repo, {"user.txt": "u\n"}, "fix(user): later", "Dee", "2026-01-08T00:00:00+00:00")
        u3 = self.upstream_commit({"other.txt": "x\nY\nZ\n"}, "upstream: more")
        run(self.repo, "advance", "--onto", u3, "--main", "main")
        seen_stack_ids |= set(self.stack_ids_on(u3))
        join2, _ = run(self.repo, "join", "--main", "main", "--target", u3)
        git(self.repo, "merge", "-q", "--ff-only", join2)
        public = self.public_closure("main")
        self.assertTrue(seen_stack_ids, "the test must have seen stack commits")
        self.assertEqual(seen_stack_ids & public, set(), "no rewritten stack commit may be reachable from main")
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", join1).split()[1:], [self.main, u2])
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", join2).split()[1:], [user, u3])
        self.assertEqual(git(self.repo, "rev-list", "--count", f"{self.main}..main", f"^{u3}"), "3", "beyond upstream: two joins and the user commit")
        # content: the personal work, the user's change and the upstream changes are all there
        files = git(self.repo, "ls-tree", "-r", "--name-only", "main").split()
        self.assertTrue({"personal.txt", "user.txt", "app.txt", "other.txt"} <= set(files))
        self.assertEqual(git(self.repo, "show", "main:other.txt"), "x\nY\nZ")
        self.assertEqual(git(self.repo, "rev-parse", "main^{tree}"), git(self.repo, "rev-parse", f"{stack.STACK_REF}^{{tree}}"))

    def stack_ids_on(self, base):
        return git(self.repo, "rev-list", "--reverse", "--no-merges", f"{base}..{stack.STACK_REF}").split()

    def test_join_is_deterministic_and_a_second_one_publishes_nothing(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", "main")
        first, _ = run(self.repo, "join", "--main", "main", "--target", u2)
        again, _ = run(self.repo, "join", "--main", "main", "--target", u2)
        self.assertEqual(first, again)
        git(self.repo, "merge", "-q", "--ff-only", first)
        none, err = run(self.repo, "join", "--main", "main", "--target", u2)
        self.assertEqual(none, "")
        self.assertIn("nothing to publish", err)

    def test_join_refuses_a_stack_that_is_not_on_the_target(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "join", "--main", "main", "--target", u2, expect=stack.EX_ERROR)

    def test_a_port_replaces_the_conflicting_commit_and_the_base_stays_put(self):
        self.build()
        u2 = self.upstream_commit({"app.txt": "a\nrewritten\nc\n"}, "upstream: rewrites the resolved line")
        run(self.repo, "advance", "--onto", u2, "--main", "main", expect=stack.EX_CONFLICT)
        # the feature written afresh against the new upstream, as an ordinary commit on top of it
        git(self.repo, "checkout", "-q", "-b", "port", u2)
        port = commit(self.repo, {"app.txt": "a\nrewritten + mine\nc\n"}, "feat(app): mine, ported", "Ann", "2026-01-09T00:00:00+00:00")
        git(self.repo, "checkout", "-q", "main")
        old = git(self.repo, "rev-list", "--reverse", f"{self.u1}..{stack.STACK_REF}").split()[0]
        _, err = run(self.repo, "advance", "--onto", u2, "--main", "main", "--port", f"{old}={port}")
        self.assertIn("verification: partial", err)
        tip = self.stack_tip()
        self.assertEqual(git(self.repo, "merge-base", tip, u2), u2, "base is the exact upstream target, not the port's base")
        subjects = git(self.repo, "log", "--format=%s", f"{u2}..{tip}").splitlines()
        self.assertIn("feat(app): mine, ported", subjects)
        self.assertNotIn("feat(app): mine", subjects)
        self.assertEqual(git(self.repo, "show", f"{tip}:app.txt"), "a\nrewritten + mine\nc")
        join, _ = run(self.repo, "join", "--main", "main", "--target", u2)
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", join).split()[1:], [self.main, u2])

    def test_a_commit_upstream_adopted_in_its_own_form_can_be_dropped(self):
        self.build()
        u2 = self.upstream_commit({"personal.txt": "upstream's own version\n"}, "upstream adopts the feature, differently")
        stack_f2 = [c for c in git(self.repo, "rev-list", "--reverse", f"{self.u1}..{stack.STACK_REF}").split()
                    if git(self.repo, "log", "-1", "--format=%s", c) == "feat(personal): file"][0]
        run(self.repo, "advance", "--onto", u2, "--main", "main", expect=stack.EX_CONFLICT)
        run(self.repo, "advance", "--onto", u2, "--main", "main", "--port", f"{stack_f2}=drop")
        tip = self.stack_tip()
        self.assertEqual(git(self.repo, "show", f"{tip}:personal.txt"), "upstream's own version")
        self.assertNotIn("feat(personal): file", git(self.repo, "log", "--format=%s", f"{u2}..{tip}").splitlines())

    def test_a_port_that_changes_unrelated_files_is_refused(self):
        self.build()
        u2 = self.upstream_commit({"app.txt": "a\nrewritten\nc\n", "other.txt": "x\nY\nz\n"}, "upstream: both")
        git(self.repo, "checkout", "-q", "-b", "port", u2)
        port = commit(self.repo, {"app.txt": "a\nrewritten + mine\nc\n", "other.txt": "tampered\n"}, "feat(app): mine, ported", "Ann")
        git(self.repo, "checkout", "-q", "main")
        old = git(self.repo, "rev-list", "--reverse", f"{self.u1}..{stack.STACK_REF}").split()[0]
        before = self.stack_tip()
        run(self.repo, "advance", "--onto", u2, "--main", "main", "--port", f"{old}={port}", expect=stack.EX_DIVERGED)
        self.assertEqual(self.stack_tip(), before)

    def test_a_port_must_name_a_stack_commit_and_be_a_single_commit(self):
        self.build()
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", "main", "--port", f"{self.u0}={self.u1}", expect=stack.EX_USAGE)

    def test_main_rewritten_underneath_is_detected(self):
        self.build()
        git(self.repo, "checkout", "-q", "-b", "rewritten", self.u1)
        commit(self.repo, {"personal.txt": "p\n"}, "rewritten history", "Ann")
        u2 = self.upstream_commit({"other.txt": "x\nY\nz\n"}, "upstream: other")
        run(self.repo, "advance", "--onto", u2, "--main", "rewritten", expect=stack.EX_ERROR)

    def test_advance_without_a_stack_or_with_a_contained_base_is_harmless(self):
        run(self.repo, "advance", "--onto", self.u1, expect=stack.EX_USAGE)
        self.build()
        before = self.stack_tip()
        run(self.repo, "advance", "--onto", self.u1)
        self.assertEqual(self.stack_tip(), before)


if __name__ == "__main__":
    unittest.main()
