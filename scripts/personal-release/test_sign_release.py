import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import sign_release as signer


def files():
    return [
        "latest.yml",
        "latest-mac.yml",
        "latest-linux.yml",
        "source.txt",
        "rebase.patch",
        "t3-0.2.7-linux-x64.tar.gz",
        "t3-0.2.7-darwin-arm64.tar.gz",
        "t3-0.2.7-win32-x64.zip",
        "T3-Code-0.2.7-arm64.zip",
        "T3-Personal-0.2.7-win-x64.zip",
        "T3-Code-0.2.7-x64.exe",
        "T3-Code-0.2.7-arm64.dmg",
    ]


def manifest(names):
    return "".join("a" * 64 + "  " + name + "\n" for name in names)


class ReleaseTests(unittest.TestCase):
    def test_valid_manifest(self):
        self.assertEqual(
            set(signer.checksums(manifest(files()), "0.2.7")), set(files())
        )

    def test_bad_assets(self):
        for names in (
            files()[:-1],
            files() + ["source.txt"],
            files() + ["../extra"],
            files() + ["SHA256SUMS"],
        ):
            with self.assertRaises(ValueError):
                signer.checksums(manifest(names), "0.2.7")
        with self.assertRaises(ValueError):
            signer.checksums(manifest(files()), "0.2.8")

    def test_digest_match(self):
        draft = {"draft": True, "assets": [{"name": "app.zip", "digest": "sha256:abc"}]}
        signer.validate_assets(draft, {"app.zip": "abc"})
        for bad in ({"app.zip": "wrong"}, {"other": "abc"}, {}):
            with self.assertRaises(ValueError):
                signer.validate_assets(draft, bad)
        draft["draft"] = False
        with self.assertRaises(ValueError):
            signer.validate_assets(draft, {"app.zip": "abc"})

    def test_stale_release(self):
        for ref, tag in [
            ("changed", "v0.2.6"),
            ("same", "v0.2.7"),
            ("same", "v0.2.8"),
            ("same", "v1.0.0"),
        ]:
            with (
                patch.object(
                    signer,
                    "api",
                    side_effect=[
                        {"commit": {"sha": ref}},
                        [{"tag_name": tag, "draft": False, "prerelease": False}],
                    ],
                ),
                self.assertRaises(ValueError),
            ):
                signer.current("same", 7)

    def test_build_trust(self):
        valid = {
            "path": signer.WORKFLOW,
            "run_number": 7,
            "head_sha": "ref",
            "head_branch": "main",
            "head_repository": {"full_name": signer.REPO},
            "conclusion": "success",
            "event": "schedule",
        }
        for field, bad in [
            ("head_sha", "old"),
            ("head_branch", "dev"),
            ("path", "other"),
            ("conclusion", "failed"),
            ("event", "push"),
            ("event", "pull_request"),
        ]:
            with (
                patch.object(signer, "api", return_value={**valid, field: bad}),
                patch.object(signer, "run") as run,
            ):
                with self.assertRaises(ValueError):
                    signer.prepare(Path("."), 1, "ref", True)
                run.assert_not_called()

    def test_publish_after_upload_and_recheck(self):
        draft = {
            "id": 11,
            "tag_name": "v0.2.7",
            "draft": True,
            "author": {"login": "github-actions[bot]"},
            "target_commitish": "abc",
            "body": f"Build https://github.com/{signer.REPO}/actions/runs/123",
            "assets": [],
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in signer.SIGNED:
                (root / name).write_bytes(b"signed")
            assets = [
                {"name": n, "digest": "sha256:" + signer.digest(root / n)}
                for n in signer.SIGNED
            ]
            with (
                patch.object(
                    signer,
                    "api",
                    side_effect=[
                        [draft],
                        {**draft, "assets": assets},
                        {"draft": False, "html_url": "test"},
                    ],
                ) as api,
                patch.object(signer, "current") as check,
                patch.object(signer, "prepare", return_value=({}, 7)),
                patch.object(signer, "run"),
            ):
                signer.publish_draft(root)
                self.assertEqual(check.call_count, 2)
                self.assertIn("draft=false", api.call_args.args)
