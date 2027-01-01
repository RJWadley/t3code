import { assert, describe, it } from "@effect/vitest";
import * as NodeServices from "@effect/platform-node/NodeServices";
import * as NodeSqliteClient from "@t3tools/shared/nodeSqliteClient";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Path from "effect/Path";
import type * as PlatformError from "effect/PlatformError";
import * as SqlClient from "effect/sql/SqlClient";

import {
  BUILD_MIGRATION_HEAD,
  LATEST_DEADLINE_BREAKING_MIGRATION_ID,
  checkMigrationHistory,
  migrationManifest,
  runMigrations,
} from "./Migrations.ts";
import {
  forkMigrations,
  runtimeMigrationHead,
  runtimeMigrationId,
  upstreamMigrationId,
  withForkMigrations,
} from "./MigrationsFork.ts";

// The fork migrations that have shipped. A database already holds each of these ids, so this list
// only grows, at the end, and an entry is never edited. Adding one here is the review step.
const SHIPPED_FORK_MIGRATIONS: Array<readonly [number, string]> = [
  [192, "ContextMilestones"],
  [194, "LeadRename"],
  [195, "CaptainRename"],
];

const firstForkId = SHIPPED_FORK_MIGRATIONS[0]![0];
const lastForkId = SHIPPED_FORK_MIGRATIONS.at(-1)![0];

const memory = NodeSqliteClient.layer({ filename: ":memory:" });

const history = Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  const rows = yield* sql<{ readonly migration_id: number; readonly name: string }>`
    SELECT migration_id, name FROM effect_sql_migrations ORDER BY migration_id
  `;
  return rows.map((row) => [row.migration_id, row.name] as const);
});

const schema = Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  const rows = yield* sql<{ readonly type: string; readonly name: string; readonly sql: string }>`
    SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name
  `;
  return rows.map((row) => `${row.type}:${row.name}:${row.sql}`);
});

// A database as the fork had deployed it when its last shipped migration was the newest. A partial
// target stops at an upstream migration, so the fork migration is applied the way the migrator does.
const deployedAtLastForkMigration = Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  yield* runMigrations({ toMigrationInclusive: upstreamMigrationId(lastForkId) });
  const done = new Set((yield* history).map(([id]) => id));
  // Every fork migration the partial target did not reach, in order, so none is missing from the history.
  for (const [id, name, load] of forkMigrations) {
    if (done.has(id)) continue;
    const migration = yield* Effect.promise(load);
    yield* migration.default;
    yield* sql`INSERT INTO effect_sql_migrations (migration_id, name) VALUES (${id}, ${name})`;
  }
});

describe("fork migration numbering", () => {
  it("lists exactly the fork migrations that have shipped", () => {
    assert.deepStrictEqual(
      forkMigrations.map(([id, name]) => [id, name] as const),
      SHIPPED_FORK_MIGRATIONS,
    );
  });

  it("numbers upstream's migrations around the fork's and never renumbers one already placed", () => {
    const one = [192];
    assert.deepStrictEqual(
      [190, 191, 192, 193, 194].map((id) => runtimeMigrationId(id, one)),
      [190, 191, 193, 194, 195],
    );
    // A later fork migration takes its own id and moves only the upstream ones after it.
    const two = [192, 197];
    assert.deepStrictEqual(
      [191, 192, 195, 196, 197, 198].map((id) => runtimeMigrationId(id, two)),
      [191, 193, 196, 198, 199, 200],
    );
    for (const forkIds of [[], one, two, [10, 20, 30]]) {
      for (let id = 1; id < 300; id += 1) {
        // Appending upstream migrations changes nothing before them, and ids keep their order.
        assert.isBelow(runtimeMigrationId(id, forkIds), runtimeMigrationId(id + 1, forkIds));
        assert.isFalse(forkIds.includes(runtimeMigrationId(id, forkIds)));
        assert.strictEqual(upstreamMigrationId(runtimeMigrationId(id, forkIds), forkIds), id);
      }
    }
    // A fork migration maps back to the upstream migration it follows.
    assert.deepStrictEqual(
      [191, 192, 193, 194].map((id) => upstreamMigrationId(id, one)),
      [191, 191, 192, 193],
    );
    assert.deepStrictEqual(
      [195, 196, 197, 198].map((id) => upstreamMigrationId(id, two)),
      [194, 195, 195, 196],
    );
    assert.strictEqual(runtimeMigrationHead(194, one), 195);
    assert.strictEqual(runtimeMigrationHead(191, one), 192);
    assert.strictEqual(runtimeMigrationHead(100, []), 100);
  });

  it("places synthetic migrations and rejects a list that could renumber shipped ones", () => {
    const load = () => Promise.resolve();
    const upstream = [191, 192, 193].map((id) => [id, `Up${id}`, load] as const);
    const placed = withForkMigrations(upstream, [[192, "Mine", load]]);
    assert.deepStrictEqual(
      placed.map(([id, name]) => [id, name]),
      [
        [191, "Up191"],
        [192, "Mine"],
        [193, "Up192"],
        [194, "Up193"],
      ],
    );
    assert.throws(() =>
      withForkMigrations(upstream, [
        [192, "A", load],
        [192, "B", load],
      ]),
    );
    assert.throws(() =>
      withForkMigrations(upstream, [
        [200, "A", load],
        [195, "B", load],
      ]),
    );
    assert.throws(() => withForkMigrations(upstream, [[0, "A", load]]));
  });

  it("refuses a fork migration above upstream's newest, which would write a database that cannot upgrade", () => {
    const load = () => Promise.resolve();
    const upstream = [190, 191].map((id) => [id, `Up${id}`, load] as const);
    // Upstream's 192 is not here yet: 194 would leave 193 open for it, and a database that ran 194
    // first would refuse the build that brings 192 (recorded as 193).
    assert.throws(
      () =>
        withForkMigrations(upstream, [
          [192, "First", load],
          [194, "Second", load],
        ]),
      /consecutive/,
    );
    const withNewest = [...upstream, [192, "Up192", load] as const];
    assert.deepStrictEqual(
      withForkMigrations(withNewest, [
        [192, "First", load],
        [194, "Second", load],
      ]).map(([id]) => id),
      [190, 191, 192, 193, 194],
    );
  });

  it("registers a gap-free, ascending manifest with the shipped ids unchanged", () => {
    assert.deepStrictEqual(
      migrationManifest.map(([id]) => id),
      Array.from({ length: BUILD_MIGRATION_HEAD }, (_, index) => index + 1),
    );
    for (const [id, name] of SHIPPED_FORK_MIGRATIONS) {
      assert.strictEqual(migrationManifest.find(([entry]) => entry === id)?.[1], name);
    }
  });

  it.effect("reports the same head as the npm launcher computes from the file names", () =>
    Effect.gen(function* () {
      const fs = yield* FileSystem.FileSystem;
      const path = yield* Path.Path;
      const ids = (yield* fs.readDirectory(path.join(import.meta.dirname, "Migrations"))).flatMap(
        (name) => {
          const id = /^(\d+)_\w+\.ts$/.exec(name)?.[1];
          return id === undefined ? [] : [Number(id)];
        },
      );
      assert.strictEqual(runtimeMigrationHead(Math.max(...ids)), BUILD_MIGRATION_HEAD);
    }).pipe(Effect.provide(NodeServices.layer)),
  );

  // Upstream writes these as its own ids, and the code compares them with recorded ones. At or past
  // the first fork id one would name a different migration, so the merge that brings one maps it
  // with runtimeMigrationId before it ships.
  it.effect("keeps upstream's id constants below the first fork id", () =>
    Effect.gen(function* () {
      const fs = yield* FileSystem.FileSystem;
      const path = yield* Path.Path;
      const source = yield* fs.readFileString(path.join(import.meta.dirname, "Migrations.ts"));
      const block = (start: RegExp, end: string) => {
        const from = source.search(start);
        assert.isAtLeast(from, 0, `${start} moved: update this guard`);
        return source.slice(from, source.indexOf(end, from));
      };
      const numbers = (text: string) => (text.match(/\b\d{2,}\b/g) ?? []).map(Number);
      const upstreamScale = [
        LATEST_DEADLINE_BREAKING_MIGRATION_ID,
        ...numbers(block(/const LONG_MIGRATION_IDS/, "]);")),
        ...numbers(block(/pending\.some\(\(\[id\]\) =>/, ")")),
      ];
      assert.isAbove(upstreamScale.length, 5);
      for (const id of upstreamScale) {
        assert.isBelow(id, firstForkId, `${id} is an upstream id: map it with runtimeMigrationId`);
      }
    }).pipe(Effect.provide(NodeServices.layer)),
  );

  // `toMigrationInclusive` takes an upstream id, so a target computed from the recorded head stops
  // somewhere else. Upstream's tests write ids as literals; this finds one written from the head.
  it.effect("finds no partial target computed from the recorded head", () =>
    Effect.gen(function* () {
      const fs = yield* FileSystem.FileSystem;
      const path = yield* Path.Path;
      const server = path.join(import.meta.dirname, "..", "..");
      const found: Array<string> = [];
      const walk = (
        directory: string,
      ): Effect.Effect<void, PlatformError.PlatformError, FileSystem.FileSystem> =>
        Effect.gen(function* () {
          for (const entry of yield* fs.readDirectory(directory)) {
            if (entry === "node_modules" || entry.startsWith(".")) continue;
            const full = path.join(directory, entry);
            const info = yield* fs.stat(full);
            if (info.type === "Directory") {
              yield* walk(full);
            } else if (/\.test\.ts$/.test(entry) && entry !== "MigrationsFork.test.ts") {
              const text = yield* fs.readFileString(full);
              for (const match of text.matchAll(/toMigrationInclusive:\s*BUILD_MIGRATION_HEAD/g)) {
                found.push(`${path.relative(server, full)}: ${match[0]}`);
              }
            }
          }
        });
      yield* walk(path.join(server, "src"));
      assert.deepStrictEqual(
        found,
        [],
        "Pass upstreamMigrationId(recordedId) so the target means the migration meant",
      );
    }).pipe(Effect.provide(NodeServices.layer)),
  );
});

describe("fork databases", () => {
  it.effect(
    "upgrades a database already at the fork's last shipped migration and keeps its data",
    () =>
      Effect.gen(function* () {
        const sql = yield* SqlClient.SqlClient;
        yield* deployedAtLastForkMigration;
        const deployed = yield* history;
        assert.deepStrictEqual(deployed.at(-1), SHIPPED_FORK_MIGRATIONS.at(-1));
        yield* sql`
          INSERT INTO context_milestone_state (
            thread_id, provider_key, compaction_key, tier, cycle, high_water, seen_at, stale_reading, retry_after, attempts
          ) VALUES ('thread-a', 'codex:x', 'c1', 70, 2, 71, 1767100000, NULL, 0, 3)
        `;

        const executed = yield* runMigrations();

        assert.deepStrictEqual(
          executed,
          migrationManifest.filter(([id]) => id > lastForkId),
        );
        const upgraded = yield* history;
        assert.deepStrictEqual(upgraded, migrationManifest);
        assert.deepStrictEqual(upgraded.slice(0, deployed.length), deployed);
        assert.deepStrictEqual(
          yield* sql`SELECT thread_id, tier, attempts FROM context_milestone_state`,
          [{ thread_id: "thread-a", tier: 70, attempts: 3 }],
        );
        assert.deepStrictEqual(yield* runMigrations(), []);
      }).pipe(Effect.provide(memory)),
  );

  it.effect("ends with one schema and one history whether it upgrades or installs clean", () =>
    Effect.gen(function* () {
      const upgraded = yield* Effect.gen(function* () {
        yield* deployedAtLastForkMigration;
        yield* runMigrations();
        return { history: yield* history, schema: yield* schema };
      }).pipe(Effect.provide(NodeSqliteClient.layer({ filename: ":memory:" })));
      const clean = yield* Effect.gen(function* () {
        yield* runMigrations();
        return { history: yield* history, schema: yield* schema };
      }).pipe(Effect.provide(NodeSqliteClient.layer({ filename: ":memory:" })));
      assert.deepStrictEqual(clean.history, migrationManifest);
      assert.deepStrictEqual(upgraded, clean);
    }),
  );

  it.effect("stops a partial target after the upstream migration it names", () =>
    Effect.gen(function* () {
      yield* runMigrations({ toMigrationInclusive: firstForkId - 1 });
      assert.deepStrictEqual((yield* history).at(-1), migrationManifest[firstForkId - 2]);
      yield* runMigrations();
      assert.deepStrictEqual(yield* history, migrationManifest);
    }).pipe(Effect.provide(memory)),
  );

  it.effect("refuses a database that recorded another name at a fork id", () =>
    Effect.gen(function* () {
      const sql = yield* SqlClient.SqlClient;
      yield* runMigrations();
      // What a database written by upstream's own build holds at upstream's 192.
      yield* sql`
        UPDATE effect_sql_migrations SET name = 'RunInstanceExecutionOrder' WHERE migration_id = ${firstForkId}
      `;
      const before = yield* history;

      const failure = yield* Effect.flip(runMigrations());

      assert.equal(failure._tag, "MigrationError");
      assert.include(
        failure.message,
        `${firstForkId}_ContextMilestones (recorded: RunInstanceExecutionOrder)`,
      );
      assert.deepStrictEqual(yield* history, before);
    }).pipe(Effect.provide(memory)),
  );

  it.effect("refuses a database that holds an id this build lacks", () =>
    Effect.gen(function* () {
      const sql = yield* SqlClient.SqlClient;
      yield* runMigrations();
      yield* sql`
        INSERT INTO effect_sql_migrations (migration_id, name)
        VALUES (${BUILD_MIGRATION_HEAD + 1}, 'FromANewerBuild')
      `;
      const newer = yield* Effect.flip(runMigrations());
      assert.include(newer.message, `${BUILD_MIGRATION_HEAD + 1}_FromANewerBuild`);
      // The service preflight reads the same history without opening a write connection.
      const recorded = (yield* history).map(([id, name]) => ({ id, name }));
      assert.include(
        checkMigrationHistory(recorded).reason,
        `${BUILD_MIGRATION_HEAD + 1}_FromANewerBuild`,
      );
    }).pipe(Effect.provide(memory)),
  );

  // A fork migration missing from the middle of a history only shows once a later migration is
  // recorded, which is the case from the first upstream migration that follows it.
  it.effect("refuses a history that skipped a fork migration", () =>
    Effect.gen(function* () {
      if (BUILD_MIGRATION_HEAD === lastForkId) return;
      const sql = yield* SqlClient.SqlClient;
      yield* runMigrations();
      yield* sql`DELETE FROM effect_sql_migrations WHERE migration_id = ${firstForkId}`;
      const skipped = yield* Effect.flip(runMigrations());
      assert.include(skipped.message, `${firstForkId}_ContextMilestones (recorded: nothing)`);
    }).pipe(Effect.provide(memory)),
  );
});
