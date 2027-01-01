// Fork-only migrations and the one place that numbers them against upstream's. An id a database
// has recorded never changes: append with the build's head plus one, never insert, and pin it in
// MigrationsFork.test.ts. Upstream's migration `u` is recorded as `u` plus one per fork id at or
// below it. See docs/operations/personal-releases.md, "Database migration numbers".

type Entry<Load> = readonly [id: number, name: string, load: Load];

export const forkMigrations = [
  [192, "ContextMilestones", () => import("./MigrationsFork/192_ContextMilestones.ts")],
  [194, "LeadRename", () => import("./MigrationsFork/194_LeadRename.ts")],
  [195, "CaptainRename", () => import("./MigrationsFork/195_CaptainRename.ts")],
] as const;

type ForkIds = ReadonlyArray<number>;

const FORK_IDS: ForkIds = forkMigrations.map(([id]) => id);

// Startup fails here, before it opens a database, if the list could renumber what has shipped.
function assertAscending(ids: ForkIds) {
  ids.forEach((id, index) => {
    if (!Number.isSafeInteger(id) || id < 1 || (index > 0 && id <= ids[index - 1]!)) {
      throw new Error(`Fork migration ids must be positive and ascending, got ${ids.join(", ")}.`);
    }
  });
}
assertAscending(FORK_IDS);

/** The id a database records for the upstream migration numbered `upstreamId`. */
export function runtimeMigrationId(upstreamId: number, forkIds: ForkIds = FORK_IDS): number {
  let id = upstreamId;
  for (const forkId of forkIds) {
    if (forkId <= id) id += 1;
  }
  return id;
}

/** The upstream migration a recorded id belongs to, or the one the fork migration follows. */
export function upstreamMigrationId(recordedId: number, forkIds: ForkIds = FORK_IDS): number {
  return recordedId - forkIds.filter((forkId) => forkId <= recordedId).length;
}

/** The highest id a database records once every upstream migration through `upstreamHead` and every fork migration has run. */
export function runtimeMigrationHead(upstreamHead: number, forkIds: ForkIds = FORK_IDS): number {
  return Math.max(runtimeMigrationId(upstreamHead, forkIds), ...forkIds);
}

/** Upstream's migrations under their recorded ids, with the fork's in their places, in id order. */
export function withForkMigrations<Load>(
  upstream: ReadonlyArray<Entry<Load>>,
  fork: ReadonlyArray<Entry<Load>>,
): ReadonlyArray<Entry<Load>> {
  const forkIds = fork.map(([id]) => id);
  assertAscending(forkIds);
  const merged = [
    ...upstream.map(([id, name, load]): Entry<Load> => [
      runtimeMigrationId(id, forkIds),
      name,
      load,
    ]),
    ...fork,
  ].toSorted((left, right) => left[0] - right[0]);
  merged.forEach(([id], index) => {
    if (index > 0 && id === merged[index - 1]![0]) {
      throw new Error(`Two migrations would record id ${id}.`);
    }
    // A fork id above upstream's newest leaves ids open for the upstream migrations a later nightly
    // brings. A database this build wrote would then hold the fork migration without them, and the
    // build that has them refuses it ("would skip"). Start the build, and so write the database, only
    // on a tree that already has upstream's migration before it.
    if (index > 0 && id !== merged[index - 1]![0] + 1) {
      throw new Error(
        `Migration ids must be consecutive: ${id} follows ${merged[index - 1]![0]}. A fork migration may only land on a build that already has the upstream migrations below it.`,
      );
    }
  });
  return merged;
}
