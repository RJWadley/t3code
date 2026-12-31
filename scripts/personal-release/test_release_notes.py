import base64
import hashlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import local_feed
import release_notes as notes
import release_source as source
import sign_release

HERE = Path(__file__).resolve().parent
ENV = {**os.environ, "GIT_AUTHOR_NAME": "Ann", "GIT_AUTHOR_EMAIL": "ann@example.com", "GIT_COMMITTER_NAME": "Cee", "GIT_COMMITTER_EMAIL": "cee@example.com",
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}
TAGS = ["v0.1.0-nightly.20260101.1", "v0.1.0-nightly.20260102.2", "v0.1.0-nightly.20260103.3"]
DESKTOP_ROOT = Path(os.environ.get("T3_DESKTOP_ROOT") or Path.home() / "Projects/t3code-personal")
DESKTOP_PARSER = DESKTOP_ROOT / "apps/desktop/src/updates/releaseNotes.ts"


def git(repo, *args, author=None):
    env = {**ENV, **({"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": f"{author.lower()}@example.com"} if author else {})}
    proc = subprocess.run(["git", *args], cwd=repo, env=env, text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def commit_on(repo, parent, files, message, author="Ann"):
    git(repo, "checkout", "-q", "--detach", parent)
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
        git(repo, "add", name)
    git(repo, "commit", "-qm", message, author=author)
    return git(repo, "rev-parse", "HEAD")


class Fixture:
    """Upstream with three nightlies; a fork with a stack that grows: release 1 carries P1 and a Captain port, release 2 adds a Captain follow-up."""

    def __init__(self, root: Path):
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "core.txt").write_text("core\n")
        git(self.repo, "add", "core.txt")
        git(self.repo, "commit", "-qm", "upstream: start", author="Up")
        self.up = [git(self.repo, "rev-parse", "HEAD")]
        for i, subject in enumerate(["fix(web): first upstream change (#101)", "fix(server): second upstream change (#102)",
                                     "feat(web): third upstream change (#103)", "perf(server): fourth upstream change (#104)"], 1):
            self.up.append(commit_on(self.repo, self.up[-1], {f"up{i}.txt": f"{i}\n"}, subject, "Up"))
        self.tag_sha = {TAGS[0]: self.up[2], TAGS[1]: self.up[4]}
        self.fork_main = commit_on(self.repo, self.up[2], {"personal.txt": "p\n"}, "feat(personal): carry a private thing")

    def stack(self, base, commits):
        head = base
        for subject, files, body in commits:
            head = commit_on(self.repo, head, files, subject + (f"\n\n{body}" if body else ""), "Robbie")
        return head

    def context(self, tag, stack_head, applied=(), plan=None):
        upstream = self.tag_sha[tag]
        candidate = git(self.repo, "commit-tree", git(self.repo, "rev-parse", f"{stack_head}^{{tree}}"), "-p", self.fork_main, "-p", upstream, "-m", f"merge {tag}")
        pr = {"number": 67294, "key": "pingdotgg/t3code#67294", "plan": plan, "applied": list(applied)} if plan else None
        return {"tag": tag, "upstream": upstream, "candidate": candidate, "stack_head": stack_head, "fork": self.fork_main,
                "tree": git(self.repo, "rev-parse", f"{candidate}^{{tree}}"), "pr": pr}


PORT = ("feat(captain): coordinate worker threads", {"captain.txt": "captain\n"}, "Upstream-PR: pingdotgg/t3code#67294\nUpstream-PR-Head: " + "a" * 40)
PERSONAL = ("feat(personal): carry a private thing", {"personal.txt": "p\n"}, "")
FOLLOWUP = ("fix(captain): follow-up from Theo's branch", {"captain2.txt": "more\n"}, "Upstream-PR: pingdotgg/t3code#67294\nUpstream-PR-Head: " + "b" * 40)


class NotesTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.f = Fixture(self.root)
        self.s1 = self.f.stack(self.f.up[2], [PERSONAL, PORT])
        self.ctx1 = self.f.context(TAGS[0], self.s1, plan={"head": "a" * 40, "state": "OPEN", "action": "noop"})
        self.s2 = self.f.stack(self.f.up[4], [PERSONAL, PORT, FOLLOWUP])
        self.follow = git(self.f.repo, "rev-parse", self.s2)
        self.ctx2 = self.f.context(TAGS[1], self.s2, applied=[self.follow], plan={"head": "b" * 40, "state": "OPEN", "action": "port-incremental",
                                                                                 "review": [{"kind": "conflict", "detail": "a later PR commit conflicts in 3 files"}]})

    def gen(self, ctx, version, name, ledger=None):
        return notes.generate(self.f.repo, ctx, version, self.root / name, ledger)

    def test_the_first_release_names_its_exact_upstream_tag_and_link_and_says_there_is_nothing_to_compare(self):
        entry = self.gen(self.ctx1, "0.2.101", "s1", self.root / "ledger.json")
        text = (self.root / "s1/release-notes.md").read_text()
        self.assertIn(f"https://github.com/pingdotgg/t3code/releases/tag/{TAGS[0]}", text)
        self.assertIn("first release the notes can compare against", text)
        self.assertIsNone(entry["previous"])
        self.assertIn(f"Built on upstream nightly {TAGS[0]}", entry["summary"][0])

    def test_the_second_release_separates_upstream_from_fork_and_compares_with_the_last_publication(self):
        ledger = self.root / "ledger.json"
        self.gen(self.ctx1, "0.2.101", "s1", ledger)
        notes.record(self.root / "s1", ledger)
        entry = self.gen(self.ctx2, "0.2.102", "s2", ledger)
        text = (self.root / "s2/release-notes.md").read_text()
        self.assertEqual(entry["previous"], "0.2.101")
        self.assertLess(text.index("## Upstream changes"), text.index("## Fork changes"))
        upstream, fork = text.split("## Fork changes")[0], text.split("## Fork changes")[1]
        self.assertIn("2 change(s) from `" + TAGS[0] + "` to `" + TAGS[1] + "`", upstream)
        self.assertIn("third upstream change", upstream)
        self.assertIn("([#103](https://github.com/pingdotgg/t3code/pull/103))", upstream)
        self.assertNotIn("personal", upstream.replace("Compared", ""))
        self.assertIn("### Captain", fork)
        self.assertIn("fix(captain): follow-up from Theo's branch (Robbie) **[new]**", fork)
        self.assertIn("carry a private thing", fork)
        self.assertRegex(fork, r"1 new, \d+ re-adapted to this upstream, 0 retired")
        self.assertIn("Ported into this release (1 PR commit(s))", fork)
        self.assertIn("a later PR commit conflicts", fork)
        self.assertIn(f"compare/{TAGS[0]}...{TAGS[1]}", text)

    def test_a_retry_reproduces_the_same_notes_and_never_overwrites_notes_for_another_candidate(self):
        first = self.gen(self.ctx1, "0.2.101", "s1")
        again = self.gen(self.ctx1, "0.2.101", "s1")
        self.assertEqual(first, again)
        self.gen(self.ctx1, "0.2.101", "fresh")  # a fresh stage (a rebuilt attempt) gives identical bytes
        self.assertEqual((self.root / "s1/release-notes.md").read_bytes(), (self.root / "fresh/release-notes.md").read_bytes())
        with self.assertRaises(notes.NotesError):
            self.gen(self.ctx2, "0.2.101", "s1")

    def test_a_failed_attempt_never_becomes_the_previous_release(self):
        ledger = self.root / "ledger.json"
        self.gen(self.ctx1, "0.2.101", "s1", ledger)  # built, but never recorded: publication failed
        entry = self.gen(self.ctx2, "0.2.102", "s2", ledger)
        self.assertIsNone(entry["previous"])
        notes.record(self.root / "s1", ledger)
        self.assertEqual(self.gen(self.ctx2, "0.2.102", "s3", ledger)["previous"], "0.2.101")
        self.assertEqual(notes.record(self.root / "s1", ledger), False, "recording twice adds nothing")
        self.assertEqual(len(json.loads(ledger.read_text())["releases"]), 1)

    def test_a_retired_fork_change_is_called_out(self):
        ledger = self.root / "ledger.json"
        self.gen(self.ctx1, "0.2.101", "s1", ledger)
        notes.record(self.root / "s1", ledger)
        s2 = self.f.stack(self.f.up[4], [PERSONAL])  # the Captain port is gone (merged upstream)
        text = self.gen(self.f.context(TAGS[1], s2), "0.2.102", "s2", ledger) and (self.root / "s2/release-notes.md").read_text()
        self.assertIn("1 retired", text)
        self.assertIn("### Retired since the previous release\n\n- feat(captain): coordinate worker threads", text)


class PinTests(unittest.TestCase):
    def test_the_pin_replays_to_the_candidate_tree_the_way_the_mac_does_and_cannot_be_moved_by_main(self):
        with TemporaryDirectory() as tmp:
            f = Fixture(Path(tmp))
            stack = f.stack(f.up[4], [PERSONAL, PORT])
            ctx = f.context(TAGS[1], stack)
            out = Path(tmp) / "pin"
            pinned = source.pin(f.repo, ctx["candidate"], ctx["upstream"], "0.2.7", out)
            self.assertEqual((pinned["fork"], pinned["tree"]), (f.fork_main, ctx["tree"]))
            self.assertEqual(source.reconstruct(f.repo, out), ctx["tree"])
            # main moves on after the candidate was made: the pin still names the main it was made from
            moved = commit_on(f.repo, f.fork_main, {"later.txt": "x\n"}, "feat(personal): landed after the candidate")
            self.assertNotEqual(source.parse_source((out / "source.txt").read_text())["fork"], moved)
            self.assertEqual(source.check(f.repo, out)["tree"], ctx["tree"])
            (out / "rebase.patch").write_bytes((out / "rebase.patch").read_bytes().replace(b"+captain", b"+Captain", 1))  # tampering is caught
            with self.assertRaises(source.PinError):
                source.check(f.repo, out)


class FeedConsumptionTests(unittest.TestCase):
    """Two consecutive releases through the real signer, then read back the way the Mac and the desktop app read them."""

    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.home = self.root / "home"
        (self.home / "stage").mkdir(parents=True)
        state = self.root / "state"
        state.mkdir()
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(state / "release-ed25519.pem")], check=True, capture_output=True)
        der = subprocess.run(["openssl", "pkey", "-in", str(state / "release-ed25519.pem"), "-pubout", "-outform", "DER"], check=True, capture_output=True).stdout
        self.public = base64.b64encode(der).decode()
        for target, value in (("STATE", state), ("PUBLIC", self.public)):  # a throwaway key pair: the real private key is never touched
            patcher = patch.object(sign_release, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(local_feed, "sign_apk", lambda src, out, code, version: shutil.copyfile(src, out))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.f = Fixture(self.root)

    def stage(self, version, ctx):
        stage = self.home / "stage" / version
        (stage / "pc").mkdir(parents=True)
        (stage / "android").mkdir()
        source.pin(self.f.repo, ctx["candidate"], ctx["upstream"], version, stage)
        (stage / "android/t3-personal.apk").write_bytes(b"apk")
        for name in (f"t3-{version}-linux-x64.tar.gz", f"t3-{version}-win32-x64.zip", f"T3-Personal-{version}-win-x64.zip"):
            (stage / "pc" / name).write_bytes(b"payload")
        (stage / "pc/latest.yml").write_text(f"version: {version}\npath: T3-Code-{version}-x64.exe\n")
        (stage / "pc/latest-linux.yml").write_text(f"version: {version}\n")
        notes.generate(self.f.repo, ctx, version, stage, self.home / "releases.json")
        notes.inject(stage, stage / "pc/latest.yml")
        return stage

    def publish(self, version, ctx):
        self.stage(version, ctx)
        local_feed.publish(self.home, version)
        return self.home / "feed"

    def verify(self, directory, version):
        env = {**os.environ, "T3_FALLBACK_TEST": "1", "T3_FALLBACK_PUBLIC_KEY": self.public}
        out = subprocess.run(["node", str(HERE / "mac/verify_release.mjs"), "verify", str(directory), version], env=env, text=True, capture_output=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return dict(line.split("=", 1) for line in out.stdout.split())

    def parse_in_the_app(self, latest):
        import yaml

        manifest = yaml.safe_load(latest.read_text())
        request = json.dumps({"version": manifest["version"], "date": "2026-12-31", "releaseNotes": manifest["releaseNotes"]})
        out = subprocess.run(["node", str(HERE / "consume_notes.mjs")], input=request, text=True, capture_output=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)["releaseNotes"][0]["items"]

    @unittest.skipUnless(DESKTOP_PARSER.exists() and (DESKTOP_ROOT / "node_modules").exists(), "needs a desktop checkout with node_modules (T3_DESKTOP_ROOT)")
    def test_two_consecutive_releases_are_signed_pinned_and_read_by_the_mac_verifier_and_the_desktop_notes_parser(self):
        s1 = self.f.stack(self.f.up[2], [PERSONAL, PORT])
        s2 = self.f.stack(self.f.up[4], [PERSONAL, PORT, FOLLOWUP])
        ctx1 = self.f.context(TAGS[0], s1, plan={"head": "a" * 40, "state": "OPEN", "action": "noop"})
        ctx2 = self.f.context(TAGS[1], s2, applied=[git(self.f.repo, "rev-parse", s2)], plan={"head": "b" * 40, "state": "OPEN", "action": "port-incremental"})
        feed = self.publish("0.2.101", ctx1)
        first_items = self.parse_in_the_app(feed / "latest.yml")
        feed = self.publish("0.2.102", ctx2)
        second_items = self.parse_in_the_app(feed / "latest.yml")
        # the Mac: signature, pinned source and the exact tree for each version; notes are part of what is signed
        for version, ctx in (("0.2.101", ctx1), ("0.2.102", ctx2)):
            verified = self.verify(feed / f"v{version}", version)
            self.assertEqual((verified["upstream"], verified["tree"]), (ctx["upstream"], ctx["tree"]))
            sums = dict(line.split("  ")[::-1] for line in (feed / f"v{version}/SHA256SUMS").read_text().splitlines())
            notes_file = feed / f"v{version}/release-notes.md"
            self.assertEqual(sums["release-notes.md"], hashlib.sha256(notes_file.read_bytes()).hexdigest())
            self.assertEqual(source.check(self.f.repo, feed / f"v{version}")["tree"], ctx["tree"])
        # the desktop app: the first bullet is the exact upstream tag and link, upstream and fork are separate bullets
        self.assertIn(f"Built on upstream nightly {TAGS[0]}", first_items[0])
        self.assertIn(f"https://github.com/pingdotgg/t3code/releases/tag/{TAGS[1]}", second_items[0])
        self.assertTrue(any(i.startswith("Upstream: 2 change(s) since " + TAGS[0]) for i in second_items))
        self.assertTrue(any(i.startswith("Fork: 1 new") for i in second_items))
        self.assertTrue(any(i.startswith("Captain: PR #67294 advanced to bbbbbbb (+1 commit") for i in second_items))
        self.assertTrue(all(len(i) <= 220 for i in second_items))
        # the ledger holds exactly the two successful publications, and a replayed publication adds nothing
        local_feed.publish(self.home, "0.2.102")
        releases = json.loads((self.home / "releases.json").read_text())["releases"]
        self.assertEqual([r["version"] for r in releases], ["0.2.101", "0.2.102"])
        self.assertEqual(releases[1]["previous"], "0.2.101")

    def test_a_manifest_without_notes_is_unchanged_by_inject_and_inject_is_idempotent(self):
        s1 = self.f.stack(self.f.up[2], [PERSONAL, PORT])
        stage = self.stage("0.2.101", self.f.context(TAGS[0], s1))
        once = (stage / "pc/latest.yml").read_text()
        notes.inject(stage, stage / "pc/latest.yml")
        self.assertEqual((stage / "pc/latest.yml").read_text(), once)
        self.assertEqual(once.count("releaseNotes:"), 1)
        self.assertTrue(once.startswith("version: 0.2.101\npath: "))


class FeedFallbackTests(unittest.TestCase):
    """Before the ledger has an entry, the last release the signed feed holds is still the release before this one."""

    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.f = Fixture(self.root)
        git(self.f.repo, "tag", TAGS[0], self.f.up[2])
        self.feed = self.root / "feed"
        # What was already published before the ledger existed: built on TAGS[0], carrying only the personal commit.
        self.publish_source("0.2.101", self.f.fork_main, self.f.up[1])
        self.publish_source("0.2.102", self.f.fork_main, self.f.up[2])
        self.s2 = self.f.stack(self.f.up[4], [PERSONAL, PORT, FOLLOWUP])
        self.ctx2 = self.f.context(TAGS[1], self.s2, plan={"head": "b" * 40, "state": "OPEN", "action": "noop"})
        self.ledger = self.root / "ledger.json"

    def publish_source(self, version, fork, upstream, text=None):
        path = self.feed / f"v{version}"
        path.mkdir(parents=True, exist_ok=True)
        (path / "source.txt").write_text(text if text is not None else f"Fork {fork}\nUpstream {upstream}\nTree {'c' * 40}\nVersion {version}\n")

    def gen(self, ctx, version, name, **kwargs):
        return notes.generate(self.f.repo, ctx, version, self.root / name, self.ledger, feed=self.feed, **kwargs)

    def text(self, name):
        return (self.root / name / "release-notes.md").read_text()

    def test_the_first_cadence_release_compares_with_the_last_signed_release_not_with_nothing(self):
        entry = self.gen(self.ctx2, "0.2.103", "s3", captain_head="c" * 40)
        text = self.text("s3")
        self.assertEqual(entry["previous"], "0.2.102")
        self.assertIn(f"**0.2.102** (upstream `{TAGS[0]}`), read from the private feed's signed source", text)
        self.assertNotIn("first release the notes can compare against", text)
        upstream = text.split("## Fork changes")[0]
        self.assertIn("2 change(s) from `" + TAGS[0] + "` to `" + TAGS[1] + "`", upstream)
        self.assertIn("third upstream change", upstream)
        self.assertIn("fourth upstream change", upstream)
        self.assertNotIn("first upstream change", upstream, "what 0.2.102 already had is not listed again")
        self.assertNotIn("second upstream change", upstream)
        fork = text.split("## Fork changes")[1]
        self.assertRegex(fork, r"3 personal commit\(s\): 2 new, 0 re-adapted to this upstream, 0 retired, 1 carried unchanged")
        self.assertIn("fix(captain): follow-up from Theo's branch (Robbie) **[new]**", fork)
        self.assertIn("(previous release: `" + "c" * 11 + "`)", fork)
        self.assertTrue(entry["summary"][1].startswith("Upstream: 2 change(s) since " + TAGS[0]))
        self.assertTrue(any(line.startswith("Fork: 2 new, 0 re-adapted, 0 retired, 1 unchanged") for line in entry["summary"]))

    def test_the_captain_summary_does_not_claim_unchanged_when_the_head_moved_since_that_release(self):
        entry = self.gen(self.ctx2, "0.2.103", "s3", captain_head="c" * 40)
        captain = [line for line in entry["summary"] if line.startswith("Captain:")]
        self.assertEqual(len(captain), 1)
        self.assertIn(f"head moved from {'c' * 7} to {'b' * 7}", captain[0])
        self.assertNotIn("unchanged", captain[0])

    def test_the_ledger_wins_once_it_has_an_entry_and_nothing_is_listed_twice(self):
        self.gen(self.ctx2, "0.2.103", "s3")
        notes.record(self.root / "s3", self.ledger)
        # 0.2.103 is published; the next nightly adds one upstream commit and the same personal commits.
        fifth = commit_on(self.f.repo, self.f.up[4], {"up5.txt": "5\n"}, "fix(server): fifth upstream change (#105)", "Up")
        git(self.f.repo, "tag", TAGS[1], self.f.up[4])
        self.f.tag_sha["v0.1.0-nightly.20260104.4"] = fifth
        stack = self.f.stack(fifth, [PERSONAL, PORT, FOLLOWUP])
        ctx = self.f.context("v0.1.0-nightly.20260104.4", stack, plan={"head": "b" * 40, "state": "OPEN", "action": "noop"})
        self.publish_source("0.2.103", self.f.fork_main, self.f.up[4])  # the feed would now offer 0.2.103 as well: the ledger entry is used
        entry = self.gen(ctx, "0.2.104", "s4")
        text = self.text("s4")
        self.assertEqual(entry["previous"], "0.2.103")
        self.assertNotIn("read from the private feed", text, "the recorded release, not the feed, is the comparison")
        upstream = text.split("## Fork changes")[0]
        self.assertIn("1 change(s) from `" + TAGS[1] + "` to", upstream)
        self.assertIn("fifth upstream change", upstream)
        for already in ("third upstream change", "fourth upstream change"):
            self.assertNotIn(already, upstream, "changes in 0.2.103's notes are not repeated")
        self.assertRegex(text.split("## Fork changes")[1], r"3 personal commit\(s\): 0 new, 0 re-adapted to this upstream, 0 retired, 3 carried unchanged")

    def test_without_a_ledger_entry_the_feed_still_gives_the_right_release_after_a_failed_ledger_write(self):
        self.publish_source("0.2.103", self.f.fork_main, self.f.up[4])  # published, but never recorded
        fifth = commit_on(self.f.repo, self.f.up[4], {"up5.txt": "5\n"}, "fix(server): fifth upstream change (#105)", "Up")
        self.f.tag_sha["v0.1.0-nightly.20260104.4"] = fifth
        stack = self.f.stack(fifth, [PERSONAL, PORT, FOLLOWUP])
        ctx = self.f.context("v0.1.0-nightly.20260104.4", stack)
        entry = self.gen(ctx, "0.2.104", "s4")
        self.assertEqual(entry["previous"], "0.2.103", "the newest signed release below this one, not an older one")

    def test_a_feed_source_that_is_not_exactly_a_signed_source_is_ignored(self):
        for index, bad in enumerate(("Fork nothing\n", f"Fork {self.f.fork_main}\nUpstream {self.f.up[2]}\nTree {'c' * 40}\nVersion 0.2.999\n")):
            self.publish_source("0.2.102", None, None, text=bad)
            entry = self.gen(self.ctx2, "0.2.103", f"bad{index}")
            self.assertIsNone(entry["previous"], "an unverifiable source is not a comparison")
            self.assertIn("first release the notes can compare against", self.text(f"bad{index}"))

    def test_a_previous_commit_this_clone_lacks_degrades_to_a_stated_gap_not_a_guess(self):
        self.publish_source("0.2.102", "f" * 40, "e" * 40)
        entry = self.gen(self.ctx2, "0.2.103", "s3")
        text = self.text("s3")
        self.assertEqual(entry["previous"], "0.2.102")
        self.assertIn("is not available here, so the list is left out", text)
        self.assertIn("the previous release's commits are not available here to compare with", text)

    def test_the_command_finds_the_feed_beside_the_ledger_and_reads_the_captain_head_from_the_config(self):
        context = self.root / "ctx.json"
        context.write_text(json.dumps({**self.ctx2, "pr": {"number": 67294, "key": "pingdotgg/t3code#67294", "plan": {"head": "b" * 40, "action": "noop"}, "applied": []}}))
        config = self.root / "tracked.json"
        config.write_text(json.dumps({"version": 1, "prs": {"pingdotgg/t3code#67294": {"legacy_ports": [{"through": "d" * 40}]}}}))
        shutil.move(str(self.feed), str(self.root / "home_feed"))
        home = self.root / "home"
        home.mkdir()
        shutil.move(str(self.root / "home_feed"), str(home / "feed"))
        code = notes.main(["generate", "--repo", str(self.f.repo), "--context", str(context), "--version", "0.2.103", "--stage", str(self.root / "cli"),
                           "--ledger", str(home / "releases.json"), "--config", str(config)])
        self.assertEqual(code, 0)
        entry = json.loads((self.root / "cli/release.json").read_text())
        self.assertEqual(entry["previous"], "0.2.102")
        self.assertIn(f"(previous release: `{'d' * 11}`)", (self.root / "cli/release-notes.md").read_text())


if __name__ == "__main__":
    unittest.main()
