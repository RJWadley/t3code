import { describe, expect, it } from "vite-plus/test";

import {
  cliReleaseAssetUrl,
  releaseAssetUrl,
  cliArchiveTarCommand,
  newestCliReleaseVersion,
  parseChecksums,
} from "./cliRelease.ts";

describe("cliRelease", () => {
  it("reads GitHub manifests from latest but pins downloads to the checked release", () => {
    const root = "https://github.com/example/fork/releases";
    const feed = root + "/latest/download/";
    expect(releaseAssetUrl(feed, "latest-linux.yml")).toBe(feed + "latest-linux.yml");
    for (const file of ["SHA256SUMS", "t3-1.2.3-linux-x64.tar.gz"]) {
      expect(cliReleaseAssetUrl("1.2.3", file, feed)).toBe(root + "/download/v1.2.3/" + file);
    }
    const custom = "https://example.org/a/b/releases/latest/download";
    expect(cliReleaseAssetUrl("1.2.3", "SHA256SUMS", custom + "?key=test")).toBe(
      custom + "/v1.2.3/SHA256SUMS?key=test",
    );
  });

  it("parses sha256sum output including binary-mode markers", () => {
    const checksums = parseChecksums(
      [
        `${"a".repeat(64)}  t3-1.2.3-linux-x64.tar.gz`,
        `${"B".repeat(64)} *t3-1.2.3-win32-x64.zip`,
        "not a checksum line",
        "",
      ].join("\n"),
    );
    expect(checksums.get("t3-1.2.3-linux-x64.tar.gz")).toBe("a".repeat(64));
    expect(checksums.get("t3-1.2.3-win32-x64.zip")).toBe("b".repeat(64));
    expect(checksums.size).toBe(2);
  });

  it("extracts with the System32 bsdtar on Windows and plain tar elsewhere", () => {
    expect(cliArchiveTarCommand("linux", {})).toBe("tar");
    expect(cliArchiveTarCommand("win32", { SystemRoot: "D:\\Win" })).toBe(
      "D:\\Win\\System32\\tar.exe",
    );
    expect(cliArchiveTarCommand("win32", {})).toBe("C:\\Windows\\System32\\tar.exe");
  });

  it("picks the newest non-draft release on the requested channel", () => {
    const releases = [
      { tag_name: "v1.2.4-preview.20260912.9", draft: true },
      { tag_name: "v1.2.4-preview.20260912.8" },
      { tag_name: "v1.2.4-nightly.20260912.7" },
      { tag_name: "desktop-preview" },
      { tag_name: "v1.2.3" },
      { tag_name: "v1.2.3-nightly.20260911.2" },
    ];
    expect(newestCliReleaseVersion(releases, "preview")).toBe("1.2.4-preview.20260912.8");
    expect(newestCliReleaseVersion(releases, "preview", { includeDrafts: true })).toBe(
      "1.2.4-preview.20260912.9",
    );
    expect(newestCliReleaseVersion(releases, "nightly")).toBe("1.2.4-nightly.20260912.7");
    expect(newestCliReleaseVersion(releases, "stable")).toBe("1.2.3");
    expect(newestCliReleaseVersion([{ tag_name: "v1.2.3" }], "preview")).toBeUndefined();
  });
});
