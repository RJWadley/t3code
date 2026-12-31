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

import fork_cadence
import fork_stack
import fork_sync as sync
from test_fork_sync import ENV, World, git

HERE = Path(__file__).resolve().parent
N1, N2, N3, N4 = (f"v0.1.0-nightly.2026010{d}.{d}" for d in (1, 2, 3, 4))

STUB = """#!/bin/bash
# Stands in for nightly.sh: records what it was handed, pins the candidate the way nightly.sh does, publishes the next 0.2.N.
set -e
echo "$T3_PERSONAL_UPSTREAM_TAG $T3_PERSONAL_CANDIDATE" >> "$STUB_LOG"
if [[ -e "$STUB_FAIL/$T3_PERSONAL_UPSTREAM_TAG" ]]; then rm "$STUB_FAIL/$T3_PERSONAL_UPSTREAM_TAG"; echo "simulated build failure" >&2; exit 1; fi
last=$(sed -n 's/^Version 0\\.2\\.//p' "$STUB_FEED/source.txt" 2>/dev/null || true); last=${last:-100}
upstream=$(python3 -c "import json,os; print(json.load(open(os.environ['T3_PERSONAL_RELEASE_CONTEXT']))['upstream'])")
python3 -B "$STUB_SCRIPTS/release_source.py" pin --repo "$STUB_REPO" --candidate "$T3_PERSONAL_CANDIDATE" --upstream "$upstream" --version "0.2.$((last+1))" --out "$STUB_STAGE" >/dev/null
mkdir -p "$STUB_FEED" && cp "$STUB_STAGE/source.txt" "$STUB_FEED/source.txt"
"""


class CadenceCase(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.w = World(Path(self._dir.name))
        self.root = self.w.root
        (self.root / "fail").mkdir()
        self.log = self.root / "builds.log"
        script = self.root / "build.sh"
        script.write_text(STUB)
        self.env = {"T3_FORK_SYNC_BUILD_SCRIPT": str(script), "STUB_LOG": str(self.log), "STUB_FAIL": str(self.root / "fail"),
                    "STUB_FEED": str(self.root / "feed"), "STUB_STAGE": str(self.root / "stage"), "STUB_REPO": str(self.w.repo),
                    "STUB_SCRIPTS": str(HERE), "T3_FORK_SYNC_FEED_SOURCE": str(self.root / "feed/source.txt")}
        patcher = patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.t1 = git(self.w.upstream, "rev-parse", "HEAD")
        git(self.w.repo, "fetch", "-q", "upstream", "tag", N1)
        with contextlib.redirect_stderr(io.StringIO()):
            assert fork_stack.main(["build", "--repo", str(self.w.repo), "--base", self.t1, "--tip", "origin/main"]) == 0
        self.reports = []
        patcher = patch.object(sync, "notify", side_effect=self.reports.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def nightly(self, tag, files=None):
        sha = self.w.upstream_commit(*(files or (f"{tag}.txt", f"{tag}\n")), tag=tag)
        return sha

    def tick(self, *extra, expect=0):
        argv = ["run", "--channel", "nightly", "--repo", str(self.w.repo), "--upstream", str(self.w.upstream), "--fork", str(self.w.fork_remote),
                "--state-dir", str(self.w.state), "--stack", "--each", "--build", "--no-gate", *extra]
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = sync.main(argv)
        self.assertEqual(code, expect, err.getvalue())
        return err.getvalue()

    def problems(self):
        """Reports about a conflict, a failed gate or a failed build."""
        return [report for report in self.reports if not report.name.endswith("-built.md")]

    def releases(self):
        """Reports that a release was built."""
        return [report for report in self.reports if report.name.endswith("-built.md")]

    def builds(self):
        return [line.split()[0] for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def state(self):
        return self.w.load_state()

    def candidate(self, tag):
        return git(self.w.repo, "rev-parse", f"refs/stack/candidates/{tag}")


class OrderedCatchUpTests(CadenceCase):
    def test_every_nightly_published_between_ticks_is_built_in_order_each_on_the_previous(self):
        shas = [self.nightly(t) for t in (N2, N3, N4)]
        main_before, refs_before = self.w.fork_main(), self.w.fork_refs()
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N3, N4], "one build per nightly, oldest first, none merged into a neighbour")
        for tag, sha in zip((N2, N3, N4), shas):
            candidate = self.candidate(tag)
            self.assertEqual(git(self.w.repo, "rev-list", "--parents", "-n", "1", candidate).split()[1:], [main_before, sha])
        # each release carries everything before it: the stack advanced through every tag, not just the last
        tree = git(self.w.repo, "rev-parse", f"{self.candidate(N4)}^{{tree}}")
        files = git(self.w.repo, "ls-tree", "-r", "--name-only", tree).split()
        self.assertTrue({f"{N2}.txt", f"{N3}.txt", f"{N4}.txt", "personal.txt"} <= set(files))
        self.assertEqual([self.state()["handled"][t]["version"] for t in (N2, N3, N4)], ["0.2.101", "0.2.102", "0.2.103"])
        self.assertEqual((self.w.fork_main(), self.w.fork_refs()), (main_before, refs_before), "nothing pushed, main untouched")
        # Every success reaches the Improvement Lead, once, naming the nightly, the release and the exact source.
        sent = [(report.name, report.read_text()) for report in self.releases()]
        self.assertEqual([name for name, _ in sent], [f"nightly-{tag}-built.md" for tag in (N2, N3, N4)])
        for (name, text), tag, sha, version in zip(sent, (N2, N3, N4), shas, ("0.2.101", "0.2.102", "0.2.103")):
            self.assertIn(f"Release built: {tag}", text)
            self.assertIn(f"`{version}`", text)
            self.assertIn(f"`{sha}`", text)
        self.tick()
        self.assertEqual(len(self.releases()), 3, "a built release is not announced again on a later tick")

    def test_a_tick_with_nothing_new_builds_nothing_and_baseline_is_remembered(self):
        self.tick()
        self.assertEqual(self.builds(), [])
        self.assertEqual(self.reports, [], "a quiet tick says nothing")
        self.assertEqual(self.state()["cadence"]["baseline"], N1)
        self.nightly(N2)
        self.tick()
        self.tick()
        self.assertEqual(self.builds(), [N2], "a published nightly is built once, however often the timer ticks")

    def test_max_per_run_bounds_a_tick_and_the_rest_continue_next_tick(self):
        for tag in (N2, N3, N4):
            self.nightly(tag)
        self.tick("--max-per-run", "2")
        self.assertEqual(self.builds(), [N2, N3])
        self.tick("--max-per-run", "2")
        self.assertEqual(self.builds(), [N2, N3, N4])

    def test_an_explicit_baseline_skips_older_nightlies_and_dry_run_only_lists(self):
        for tag in (N2, N3, N4):
            self.nightly(tag)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            sync.main(["run", "--channel", "nightly", "--repo", str(self.w.repo), "--upstream", str(self.w.upstream), "--fork", str(self.w.fork_remote),
                       "--state-dir", str(self.w.state), "--stack", "--each", "--dry-run", "--baseline", N3])
        self.assertEqual(json.loads(out.getvalue())["pending"], [N4])
        self.assertEqual(self.builds(), [])

    def test_never_pushes_and_refuses_the_push_flag(self):
        self.nightly(N2)
        self.tick("--push", expect=sync.EX_USAGE)

    def test_a_second_run_while_one_is_working_exits_busy(self):
        self.nightly(N2)
        import fcntl

        self.w.state.mkdir(exist_ok=True)
        with open(self.w.state / "sync.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.tick(expect=sync.EX_BUSY)
        self.assertEqual(self.builds(), [])


class RecoveryTests(CadenceCase):
    def test_a_kill_between_verifying_and_building_resumes_with_the_kept_candidate_and_integrates_nothing_twice(self):
        for tag in (N2, N3):
            self.nightly(tag)
        calls = {"n": 0}
        real = fork_cadence.build_and_record

        def killed_once(ctx, state, tag, backoff=False):
            calls["n"] += 1
            if calls["n"] == 2:  # the process dies right after N3 was verified and before its build began
                raise KeyboardInterrupt
            return real(ctx, state, tag, backoff)

        with patch.object(fork_cadence, "build_and_record", killed_once), self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(self.builds(), [N2])
        kept = self.candidate(N3)
        handled = self.state()["handled"][N3]
        self.assertEqual((handled["status"], handled.get("built")), ("verified", None))
        with patch.object(fork_cadence, "integrate_stack", side_effect=AssertionError("integrated again after a restart")):
            self.tick()
        self.assertEqual(self.builds(), [N2, N3])
        self.assertEqual(self.candidate(N3), kept, "the same candidate was built, not a regenerated one")

    def test_a_failed_build_is_reported_once_retried_after_a_delay_and_holds_later_nightlies_back(self):
        for tag in (N2, N3, N4):
            self.nightly(tag)
        (self.root / "fail" / N3).write_text("")
        self.tick("--max-per-run", "5", expect=1)
        self.assertEqual(self.builds(), [N2, N3], "N4 must not be built while N3 has no release")
        self.assertEqual(len(self.problems()), 1)
        self.assertIn("build failed", self.problems()[0].read_text().lower())
        self.assertEqual([r.name for r in self.releases()], [f"nightly-{N2}-built.md"], "only the release that was built is announced")
        entry = self.state()["handled"][N3]
        self.assertEqual((entry["attempts"], entry.get("built")), (1, None))
        self.tick()  # the delay has not passed: waiting is not a failure and starts nothing
        self.assertEqual(self.builds(), [N2, N3])
        self.assertEqual(len(self.problems()), 1, "no repeated page while it waits")
        state = self.state()
        state["handled"][N3]["retry_after"] = time.time() - 1
        sync.save_state(sync.Paths(self.w.state), "nightly", state)
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N3, N3, N4])
        self.assertEqual([self.state()["handled"][t]["version"] for t in (N2, N3, N4)], ["0.2.101", "0.2.102", "0.2.103"])
        self.assertEqual(len(self.problems()), 1)
        self.assertEqual([r.name for r in self.releases()], [f"nightly-{t}-built.md" for t in (N2, N3, N4)], "the retry that succeeded is announced")

    def test_a_build_that_pinned_the_wrong_source_is_not_recorded_as_built(self):
        self.nightly(N2)
        self.tick()  # N2 built and published with a correct pin
        self.nightly(N3)
        feed_source = self.root / "feed/source.txt"
        with patch.dict(os.environ, {"T3_FORK_SYNC_BUILD_SCRIPT": str(self.root / "wrong.sh")}):
            (self.root / "wrong.sh").write_text(f'#!/bin/bash\necho "$T3_PERSONAL_UPSTREAM_TAG $T3_PERSONAL_CANDIDATE" >> "{self.log}"\n'
                                                f'printf "Fork {"0" * 40}\\nUpstream {"1" * 40}\\nTree {"2" * 40}\\nVersion 0.2.102\\n" > "{feed_source}"\n')
            self.tick(expect=1)
        self.assertIsNone(self.state()["handled"][N3].get("built"))
        self.assertIn("pins upstream", self.state()["handled"][N3]["last_error"])

    def test_a_conflict_stops_the_line_is_reported_once_and_resolving_it_lets_later_nightlies_through(self):
        self.w.fork_commit("app.txt", "one\nmine\nthree\n")
        git(self.w.repo, "fetch", "-q", "origin")
        with contextlib.redirect_stderr(io.StringIO()):
            assert fork_stack.main(["build", "--repo", str(self.w.repo), "--base", self.t1, "--tip", "origin/main", "--replace"]) == 0
        self.nightly(N2)
        self.w.upstream_commit("app.txt", "one\ntheirs\nthree\n", tag=N3)
        self.nightly(N4)
        self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertEqual(self.builds(), [N2])
        self.tick("--max-per-run", "5", expect=sync.EX_BLOCKED)
        self.assertEqual(self.builds(), [N2])
        self.assertEqual(len(self.problems()), 1, "the same conflict is reported once")
        self.assertIn("`app.txt`", self.problems()[0].read_text())
        # a person merges the tag into main and resolves the conflict by hand; the line moves on
        git(self.w.repo, "fetch", "-q", "upstream", "tag", N3)
        git(self.w.repo, "checkout", "-q", "main")
        git(self.w.repo, "reset", "-q", "--hard", "origin/main")
        subprocess.run(["git", "merge", "-q", N3], cwd=self.w.repo, env=ENV, capture_output=True)
        (self.w.repo / "app.txt").write_text("one\nmine and theirs\nthree\n")
        git(self.w.repo, "add", "app.txt")
        git(self.w.repo, "commit", "-qm", "merge upstream N3 (resolved)")
        git(self.w.repo, "push", "-q", "origin", "main")
        self.tick("--max-per-run", "5")
        self.assertEqual(self.builds(), [N2, N4], "N3 is in main now (nothing to build for it); N4 follows")
        self.assertEqual(git(self.w.repo, "show", f"{self.candidate(N4)}:app.txt"), "one\nmine and theirs\nthree", "N4 carries the person's resolution")


class GuardTests(unittest.TestCase):
    def run_nightly(self, home: Path, **env):
        return subprocess.run(["bash", str(HERE / "nightly.sh")], env={**os.environ, "HOME": str(home), **env}, text=True, capture_output=True, timeout=60)

    def test_once_the_cadence_owns_builds_a_bare_nightly_run_does_nothing(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / ".local/share/t3-personal"
            root.mkdir(parents=True)
            (root / "feed.env").write_text("T3_PERSONAL_FEED_URL=https://example.invalid/\n")
            (root / "cadence-owns-builds").write_text("")
            bare = self.run_nightly(Path(tmp))
            self.assertEqual(bare.returncode, 0)
            self.assertIn("cadence owns builds", bare.stderr)
            pinned = self.run_nightly(Path(tmp), T3_PERSONAL_CANDIDATE="a" * 40, T3_PERSONAL_UPSTREAM_TAG=N2)
            self.assertNotIn("cadence owns builds", pinned.stderr, "the cadence's own candidate build is let through")
            self.assertNotEqual(pinned.returncode, 0, "…and then fails here only because this sandbox has no repository")


if __name__ == "__main__":
    unittest.main()


class CaptainCadenceTests(unittest.TestCase):
    """The tracked PR rides along: each nightly's release ports exactly the PR commits that appeared since the one before."""

    def test_each_nightly_ports_only_the_pr_commits_new_since_the_previous_release(self):
        from test_fork_pr import T1, PrWorld, commit  # the PR fixture: upstream, PR #7, a fork whose stack carries a port with trailers

        with TemporaryDirectory() as tmp:
            w = PrWorld(Path(tmp))
            fork = Path(tmp) / "fork.git"
            git(Path(tmp), "init", "-q", "--bare", str(fork))
            git(w.repo, "push", "-q", str(fork), "HEAD:refs/heads/main")
            script = Path(tmp) / "build.sh"
            script.write_text(STUB)
            log = Path(tmp) / "builds.log"
            env = {"T3_FORK_SYNC_BUILD_SCRIPT": str(script), "STUB_LOG": str(log), "STUB_FAIL": str(Path(tmp) / "fail"), "STUB_FEED": str(Path(tmp) / "feed"),
                   "STUB_STAGE": str(Path(tmp) / "stage"), "STUB_REPO": str(w.repo), "STUB_SCRIPTS": str(HERE),
                   "T3_FORK_SYNC_FEED_SOURCE": str(Path(tmp) / "feed/source.txt")}
            (Path(tmp) / "fail").mkdir()
            p3 = w.pr_commit({"feature/c.txt": "c1\n"}, "feat: c", author="Theo")
            w.up_commit({"up2.txt": "2\n"})
            git(w.up, "tag", N2)
            err = io.StringIO()

            def tick():
                argv = ["run", "--channel", "nightly", "--repo", str(w.repo), "--upstream", str(w.up), "--fork", str(fork), "--state-dir", str(w.state),
                        "--stack", "--each", "--build", "--no-gate", "--track-pr", "7", "--pr-port", "--pr-info", str(w.info), "--max-per-run", "5"]
                with patch.dict(os.environ, env), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    return sync.main(argv)

            # baseline = the newest nightly main holds (the fixture's T1); N2 is the first to build
            self.assertEqual(tick(), 0, err.getvalue())
            p4 = w.pr_commit({"feature/d.txt": "d1\n"}, "fix: d", author="Paddy")
            w.up_commit({"up3.txt": "3\n"})
            git(w.up, "tag", N3)
            self.assertEqual(tick(), 0, err.getvalue())
            self.assertEqual(log.read_text().split()[0::2], [N2, N3])
            contexts = [json.loads((w.state / "context" / f"{t}.json").read_text()) for t in (N2, N3)]
            self.assertEqual([c["pr"]["applied"] for c in contexts], [[p3], [p4]], "p3 rides in the first release only; the second takes just p4")
            self.assertEqual(w.fork_refs() if hasattr(w, "fork_refs") else git(fork, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
            tree = git(w.repo, "ls-tree", "-r", "--name-only", f"{git(w.repo, 'rev-parse', f'refs/stack/candidates/{N3}')}^{{tree}}").split()
            self.assertTrue({"feature/c.txt", "feature/d.txt", "up3.txt"} <= set(tree), "the last release carries both PR commits and every upstream change")
