import { assert, describe, it } from "@effect/vitest";
import {
  OrchestrationV2AppThreadJson,
  OrchestrationV2TurnItemJson,
} from "@t3tools/contracts/orchestrationV2";
import * as NodeSqliteClient from "@t3tools/shared/nodeSqliteClient";
import * as Effect from "effect/Effect";
import * as Schema from "effect/Schema";
import * as SqlClient from "effect/sql/SqlClient";

import { migrationManifest, runMigrations } from "./Migrations.ts";
import { forkMigrations, upstreamMigrationId } from "./MigrationsFork.ts";
import legacy from "./MigrationsFork/legacyLeadRows.fixture.json" with { type: "json" };

// Rows the Lead build wrote, taken from a run of its own code (a lead that asked a question,
// took over a thread and gave it back, and one whose role ended; and the receipts of those commands).
// The test upgrades a database that deployed before the rename and holds these.

type Table = { readonly columns: ReadonlyArray<string>; readonly rows: ReadonlyArray<Row> };
type Row = Record<string, string | null>;
const tables = legacy as unknown as Record<string, Table>;

const KEYS: Record<string, string> = {
  lead: "captain",
  leadEndedAt: "captainEndedAt",
  leadThread: "captainThread",
};
const TYPES: Record<string, string> = {
  "thread.lead.set": "thread.captain.set",
  "thread.lead.assign": "thread.captain.assign",
  "lead_question.record": "captain_question.record",
  "lead_status.record": "captain_status.record",
};

/** What the rename should leave of a stored JSON object: its top-level keys renamed, nothing else touched. */
const renamedTopLevel = (text: string) =>
  Object.fromEntries(
    Object.entries(JSON.parse(text) as Record<string, unknown>).map(([key, value]) => [
      KEYS[key] ?? key,
      value,
    ]),
  );

const decodeThread = Schema.decodeUnknownSync(OrchestrationV2AppThreadJson);
const decodeItem = Schema.decodeUnknownSync(OrchestrationV2TurnItemJson);

const memory = NodeSqliteClient.layer({ filename: ":memory:" });

// 194 is the lead rename: a database a Lead build wrote (0.2.104 to 0.2.106) has run it.
const FORK_MIGRATION_BEFORE_RENAME = 194;
const RENAME_ID = forkMigrations.find(([, name]) => name === "CaptainRename")![0];

// The fork as it was deployed with Leads: upstream through 192, then fork migration 194 (the lead
// rename), recorded the way the migrator does.
const insertLegacyRows = Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  for (const [table, { columns, rows }] of Object.entries(tables)) {
    for (const row of rows) {
      const names = columns.map((column) => `"${column}"`).join(", ");
      const marks = columns.map(() => "?").join(", ");
      yield* sql.unsafe(
        `INSERT INTO "${table}" (${names}) VALUES (${marks})`,
        columns.map((column) => row[column] ?? null),
      );
    }
  }
  // The story that wrote the rows above never records a status; its receipt reads like the others.
  yield* sql`
    INSERT INTO orchestration_command_receipts (
      command_id, aggregate_kind, aggregate_id, accepted_at, result_sequence, status, error, command_type
    )
    SELECT 'server:lead-status:synthetic', aggregate_kind, aggregate_id, accepted_at, result_sequence, status, error, 'lead_status.record'
    FROM orchestration_command_receipts LIMIT 1
  `;
});

const deployedWithLeads = Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  yield* runMigrations({ toMigrationInclusive: upstreamMigrationId(FORK_MIGRATION_BEFORE_RENAME) });
  const [, name, load] = forkMigrations.find(([id]) => id === FORK_MIGRATION_BEFORE_RENAME)!;
  yield* (yield* Effect.promise(load)).default;
  yield* sql`INSERT INTO effect_sql_migrations (migration_id, name) VALUES (${FORK_MIGRATION_BEFORE_RENAME}, ${name})`;
  yield* insertLegacyRows;
});

const read = (table: string, key: string) =>
  Effect.gen(function* () {
    const sql = yield* SqlClient.SqlClient;
    const rows = yield* sql.unsafe<Row>(`SELECT * FROM "${table}" ORDER BY "${key}"`);
    return rows;
  });

describe("renaming leads to captains in a database that has them", () => {
  it.effect("upgrades only the names, leaves every other column as it was, and stays done", () =>
    Effect.gen(function* () {
      yield* deployedWithLeads;
      // The fixture really holds each kind of old name, or the checks below prove nothing.
      const before = {
        events: yield* read("orchestration_events", "sequence"),
        threads: yield* read("orchestration_v2_projection_threads", "thread_id"),
        items: yield* read("orchestration_v2_projection_turn_items", "turn_item_id"),
        receipts: yield* read("orchestration_command_receipts", "command_id"),
      };
      const oldKeys = (rows: ReadonlyArray<Row>) =>
        rows.flatMap((row) => Object.keys(JSON.parse(row.payload_json!)).filter((k) => k in KEYS));
      assert.includeMembers(oldKeys(before.events), ["lead", "leadEndedAt", "leadThread"]);
      assert.includeMembers(oldKeys(before.threads), ["lead", "leadEndedAt"]);
      assert.includeMembers(oldKeys(before.items), ["leadThread"]);
      assert.includeMembers(
        before.receipts.map((row) => row.command_type!),
        Object.keys(TYPES),
      );

      const executed = yield* runMigrations();

      // Upstream's next migration and the rename, in the ids the fork records for them.
      assert.deepStrictEqual(
        executed,
        migrationManifest.filter(([id]) => id > FORK_MIGRATION_BEFORE_RENAME),
      );
      assert.strictEqual(executed.at(-1)?.[0], RENAME_ID);

      const after = {
        events: yield* read("orchestration_events", "sequence"),
        threads: yield* read("orchestration_v2_projection_threads", "thread_id"),
        items: yield* read("orchestration_v2_projection_turn_items", "turn_item_id"),
        receipts: yield* read("orchestration_command_receipts", "command_id"),
      };
      for (const group of ["events", "threads", "items"] as const) {
        assert.strictEqual(after[group].length, before[group].length);
        before[group].forEach((row, index) => {
          const now = after[group][index]!;
          assert.deepStrictEqual(JSON.parse(now.payload_json!), renamedTopLevel(row.payload_json!));
          // Nothing but the payload changes, ids included.
          assert.deepStrictEqual({ ...now, payload_json: 0 }, { ...row, payload_json: 0 });
        });
        assert.deepStrictEqual(oldKeys(after[group]), []);
      }
      before.receipts.forEach((row, index) => {
        const now = after.receipts[index]!;
        assert.strictEqual(now.command_type, TYPES[row.command_type!] ?? row.command_type);
        assert.deepStrictEqual({ ...now, command_type: 0 }, { ...row, command_type: 0 });
      });

      assert.deepStrictEqual(yield* runMigrations(), []);
    }).pipe(Effect.provide(memory)),
  );

  it.effect(
    "renames a database that still has lead rows and ran only nightly 7058, running the lead rename and then CaptainRename",
    () =>
      Effect.gen(function* () {
        const sql = yield* SqlClient.SqlClient;
        // What a 7058 build writes: upstream through 192, recorded as 193, and the fork's 192 below it.
        yield* runMigrations({ toMigrationInclusive: 192 });
        const before = (yield* sql<{ readonly migration_id: number }>`
        SELECT migration_id FROM effect_sql_migrations ORDER BY migration_id
      `).map((row) => row.migration_id);
        assert.deepStrictEqual(before.slice(-2), [192, 193]);
        yield* insertLegacyRows;

        const executed = yield* runMigrations();

        assert.deepStrictEqual(
          executed.map(([id, name]) => `${id}_${name}`),
          [`194_LeadRename`, `${RENAME_ID}_CaptainRename`],
        );
        const threads = yield* read("orchestration_v2_projection_threads", "thread_id");
        assert.isTrue(threads.some((row) => "captain" in JSON.parse(row.payload_json!)));
        assert.isFalse(threads.some((row) => "lead" in JSON.parse(row.payload_json!)));
        assert.deepStrictEqual(yield* runMigrations(), []);
      }).pipe(Effect.provide(memory)),
  );

  it.effect("leaves rows that name no lead, and text that says lead, alone", () =>
    Effect.gen(function* () {
      const sql = yield* SqlClient.SqlClient;
      yield* deployedWithLeads;
      yield* sql`
        UPDATE orchestration_v2_projection_threads
        SET title = 'The lead', payload_json = json_set(payload_json, '$.note', 'lead', '$.nested', json('{"lead":true}'))
        WHERE thread_id = (SELECT thread_id FROM orchestration_v2_projection_threads LIMIT 1)
      `;
      const marked = yield* sql<{ readonly thread_id: string; readonly payload_json: string }>`
        SELECT thread_id, payload_json FROM orchestration_v2_projection_threads WHERE title = 'The lead'
      `;
      yield* runMigrations();
      const now = yield* sql<{ readonly payload_json: string; readonly title: string }>`
        SELECT title, payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ${marked[0]!.thread_id}
      `;
      const payload = JSON.parse(now[0]!.payload_json) as Record<string, unknown>;
      assert.strictEqual(now[0]!.title, "The lead");
      assert.strictEqual(payload.note, "lead");
      // Only the top level is a thread's own; a key deeper down is somebody's data.
      assert.deepStrictEqual(payload.nested, { lead: true });
      assert.isFalse("lead" in payload);
    }).pipe(Effect.provide(memory)),
  );

  it.effect(
    "leaves what an upgraded database reads as threads and markers the new code decodes",
    () =>
      Effect.gen(function* () {
        yield* deployedWithLeads;
        yield* runMigrations();
        const threads = yield* read("orchestration_v2_projection_threads", "thread_id");
        const decoded = threads.map((row) => decodeThread(JSON.parse(row.payload_json!)));
        // One thread is still a lead (now a captain), another's role ended.
        assert.isTrue(decoded.some((thread) => thread.captain != null));
        assert.isTrue(decoded.some((thread) => thread.captainEndedAt != null));
        const items = yield* read("orchestration_v2_projection_turn_items", "turn_item_id");
        const markers = items.flatMap((row) => {
          const item = decodeItem(JSON.parse(row.payload_json!));
          return item.type === "system_notice" && item.captainThread !== undefined
            ? [item.captainThread]
            : [];
        });
        assert.isAbove(markers.length, 0);
      }).pipe(Effect.provide(memory)),
  );

  it.effect("installs a clean database with the same history an upgrade ends on", () =>
    Effect.gen(function* () {
      const sql = yield* SqlClient.SqlClient;
      yield* runMigrations();
      const ids = (yield* sql<{ readonly migration_id: number }>`
        SELECT migration_id FROM effect_sql_migrations ORDER BY migration_id
      `).map((row) => row.migration_id);
      assert.deepStrictEqual(
        ids,
        migrationManifest.map(([id]) => id),
      );
    }).pipe(Effect.provide(memory)),
  );
});
