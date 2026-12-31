"""Stage immutable versions, then expose their update manifests on the private feed."""

import argparse
import os
import re
import shutil
import tempfile
from pathlib import Path

from release_notes import record as record_publication
from sign_release import digest, require, sign_apk, sign_manifest


def published_versions(feed, number):
    """Every release the feed holds (immutable v0.2.N directories that carry a signed manifest) plus the one being published."""
    held = {int(p.name.rsplit(".", 1)[1]) for p in feed.glob("v0.2.*") if re.fullmatch(r"v0\.2\.[1-9]\d*", p.name) and (p / "SHA256SUMS").exists()}
    return sorted(held | {number})


def publish(home, version, mac=False):
    require(re.fullmatch(r"0\.2\.[1-9]\d*", version), "Invalid version")
    number = int(version.split(".")[-1])
    stage = home / "stage" / version
    feed = home / "feed"
    if mac:
        feed /= "mac"
    feed.mkdir(parents=True, exist_ok=True)
    final = feed / f"v{version}"
    latest = feed / ("latest-mac.yml" if mac else "latest-linux.yml")
    if latest.exists():
        match = re.search(r"^version: 0\.2\.(\d+)$", latest.read_text(), re.MULTILINE)
        require(match and int(match[1]) <= number, "Refusing rollback")
    if not final.exists():
        with tempfile.TemporaryDirectory(dir=home) as work:
            root = Path(work)
            payload = root / "payload"
            payload.mkdir()
            if mac:
                origin = stage / "mac"
                names = [
                    "latest-mac.yml",
                    f"t3-{version}-darwin-arm64.tar.gz",
                    f"T3-Code-{version}-arm64.zip",
                ]
                recorded = {
                    line[66:]: line[:64]
                    for line in (origin / "SHA256SUMS").read_text().splitlines()
                }
                for name in names:
                    require(
                        digest(origin / name) == recorded[name], "Corrupt Mac transfer"
                    )
            else:
                origin = stage / "pc"
                names = [
                    "latest.yml",
                    "latest-linux.yml",
                    f"t3-{version}-linux-x64.tar.gz",
                    f"t3-{version}-win32-x64.zip",
                    f"T3-Personal-{version}-win-x64.zip",
                ]
                for item in ["source.txt", "rebase.patch"]:
                    shutil.copyfile(stage / item, payload / item)
                # A signed, ascending index of what the feed holds, so the Mac can build every release in order, not just the latest.
                (payload / "versions.txt").write_text("".join(f"0.2.{n}\n" for n in published_versions(feed, number)))
                if (stage / "release.json").exists():
                    # The notes are signed with everything else, so what the feed says about a release cannot be swapped.
                    require((stage / "release-notes.md").stat().st_size > 0, "Empty release notes")
                    shutil.copyfile(stage / "release-notes.md", payload / "release-notes.md")
                require(
                    (payload / "source.txt")
                    .read_text()
                    .endswith(f"Version {version}\n"),
                    "Mismatched source",
                )
                sign_apk(
                    stage / "android/t3-personal.apk",
                    payload / "t3-personal.apk",
                    1000 + number,
                    version,
                )
                (payload / "t3-personal.apk.idsig").unlink(missing_ok=True)
            for name in names:
                require((origin / name).stat().st_size > 0, f"Empty {name}")
                if name.endswith(".yml"):
                    require(
                        f"version: {version}"
                        in (origin / name).read_text().splitlines(),
                        "Invalid manifest",
                    )
                shutil.copyfile(origin / name, payload / name)
            sign_manifest(payload, {p.name: digest(p) for p in payload.iterdir()})
            (payload / "public.der").unlink()
            payload.rename(final)
    with tempfile.TemporaryDirectory(dir=home) as work:
        for item in sorted(
            final.iterdir(),
            key=lambda p: (
                p.name == latest.name,
                p.name.startswith("latest"),
                p.name.startswith("SHA256SUMS"),
            ),
        ):
            if item.name.startswith("t3-") and item.name.endswith((".tar.gz", ".zip")):
                continue
            dest = feed / item.name
            if dest.exists() and dest.samefile(item):
                continue
            tmp = Path(work) / item.name
            os.link(item, tmp)
            tmp.replace(dest)
    if not mac and (stage / "release.json").exists():
        # Only now is this "the previous successful publication" for the next release's notes.
        record_publication(stage, home / "releases.json")
    print("Published", version, "in", feed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("--mac", action="store_true")
    args = parser.parse_args()
    publish(Path.home() / ".local/share/t3-personal", args.version, args.mac)
