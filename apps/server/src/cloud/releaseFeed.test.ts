import { describe, expect, it } from "vite-plus/test";
import { PERSONAL_RELEASE_FEED_URL, cliReleaseAssetUrl } from "@t3tools/shared/cliRelease";

import { resolveReleaseFeed } from "./releaseFeed.ts";

const mirror = { organization: "Example Corp", feedUrl: "https://updates.example.com/t3/" };

describe("resolveReleaseFeed", () => {
  it("sends an unconfigured personal build to the fork's GitHub latest feed", () => {
    for (const currentVersion of ["0.2.1", "0.2.37"]) {
      expect(
        resolveReleaseFeed({ mirror: undefined, environmentBaseUrl: undefined, currentVersion }),
      ).toEqual({
        organization: "RJWadley",
        feedUrl: "https://github.com/RJWadley/t3code/releases/latest/download/",
        managed: false,
      });
    }
  });

  it("pins the personal feed's archives and checksums to the release it named", () => {
    for (const file of ["SHA256SUMS", "t3-0.2.7-linux-x64.tar.gz"]) {
      expect(cliReleaseAssetUrl("0.2.7", file, PERSONAL_RELEASE_FEED_URL)).toBe(
        `https://github.com/RJWadley/t3code/releases/download/v0.2.7/${file}`,
      );
    }
  });

  it("keeps stock builds on the upstream index", () => {
    for (const currentVersion of [
      "0.1.18",
      "0.3.0",
      "0.2.0-nightly.20261201.1",
      "0.2.1-preview.20261201.1",
      "1.2.0",
    ]) {
      expect(
        resolveReleaseFeed({ mirror: undefined, environmentBaseUrl: undefined, currentVersion }),
      ).toBeUndefined();
    }
  });

  it("lets the managed policy's mirror and then the environment override the personal feed", () => {
    expect(
      resolveReleaseFeed({
        mirror,
        environmentBaseUrl: "https://env.example.com/",
        currentVersion: "0.2.5",
      }),
    ).toEqual({ ...mirror, managed: true });
    // The environment replaces only the download host, as it does for a stock build.
    expect(
      resolveReleaseFeed({
        mirror: undefined,
        environmentBaseUrl: "https://env.example.com/",
        currentVersion: "0.2.5",
      }),
    ).toBeUndefined();
    expect(
      resolveReleaseFeed({
        mirror: undefined,
        environmentBaseUrl: "   ",
        currentVersion: "0.2.5",
      })?.feedUrl,
    ).toBe(PERSONAL_RELEASE_FEED_URL);
  });
});
