// Runs the desktop updater's REAL release-notes normalizer over a manifest's releaseNotes.
// stdin: {"version", "date", "releaseNotes"}; stdout: the normalized groups. The checkout to read is T3_DESKTOP_ROOT
// (it needs its node_modules); nothing in it is written.
const root = process.env.T3_DESKTOP_ROOT || `${process.env.HOME}/Projects/t3code-personal`;
const { normalizeDesktopUpdateReleaseNotes } = await import(
  `${root}/apps/desktop/src/updates/releaseNotes.ts`
);
const { desktopUpdateChannelOf } = await import(`${root}/packages/shared/src/cliRelease.ts`);
const input = JSON.parse(
  await new Promise((resolve) => {
    let s = "";
    process.stdin.on("data", (d) => (s += d));
    process.stdin.on("end", () => resolve(s));
  }),
);
const channel = desktopUpdateChannelOf(input.version);
console.log(
  JSON.stringify({
    channel,
    ...normalizeDesktopUpdateReleaseNotes(input.releaseNotes, input.version, channel, input.date),
  }),
);
