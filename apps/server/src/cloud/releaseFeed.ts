import {
  PERSONAL_RELEASE_FEED_URL,
  PERSONAL_RELEASE_ORGANIZATION,
  isPersonalReleaseVersion,
} from "@t3tools/shared/cliRelease";

/**
 * A release feed that both names the newest version (its `latest-*.yml` manifest) and serves
 * that release's files, so no lookup falls back to the upstream release index.
 */
export interface ReleaseFeed {
  readonly organization: string;
  readonly feedUrl: string;
  /** A managed policy's mirror, which also withdraws cached runtimes the feed stopped listing. */
  readonly managed: boolean;
}

/**
 * Where updates for this build come from, or `undefined` for stock behavior (the upstream
 * release index, with the environment's base URL replacing only the download host).
 *
 * Explicit settings win, in order: the managed policy's mirror, then `T3CODE_RELEASE_BASE_URL`.
 * Only a personal fork build (`0.2.x`) that nothing configured falls back to the fork's feed.
 */
export function resolveReleaseFeed(input: {
  readonly mirror: { readonly organization: string; readonly feedUrl: string } | undefined;
  readonly environmentBaseUrl: string | undefined;
  readonly currentVersion: string;
}): ReleaseFeed | undefined {
  if (input.mirror !== undefined) return { ...input.mirror, managed: true };
  if (input.environmentBaseUrl?.trim()) return undefined;
  return isPersonalReleaseVersion(input.currentVersion)
    ? {
        organization: PERSONAL_RELEASE_ORGANIZATION,
        feedUrl: PERSONAL_RELEASE_FEED_URL,
        managed: false,
      }
    : undefined;
}
