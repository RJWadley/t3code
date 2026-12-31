import * as Effect from "effect/Effect";
import * as SqlClient from "effect/sql/SqlClient";

// Captain mode became T3 Leads. Renames what this fork stored under the old names, once: a thread's
// `captain` and `captainEndedAt`, a timeline marker's `captainThread` (top-level keys only), and the
// command types receipts remember. Ids that say "captain" are identifiers and stay; the code that
// looks for the old prefix is in packages/shared/src/legacyCaptain.ts.

const RENAMED_KEYS = [
  ["captain", "lead"],
  ["captainEndedAt", "leadEndedAt"],
  ["captainThread", "leadThread"],
] as const;

const RENAMED_COMMAND_TYPES = [
  ["thread.captain.set", "thread.lead.set"],
  ["thread.captain.assign", "thread.lead.assign"],
  ["captain_question.record", "lead_question.record"],
  ["captain_status.record", "lead_status.record"],
] as const;

const JSON_COLUMNS = [
  ["orchestration_events", "payload_json"],
  ["orchestration_v2_projection_threads", "payload_json"],
  ["orchestration_v2_projection_turn_items", "payload_json"],
] as const;

export default Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  const exists = (table: string) =>
    sql<{ readonly name: string }>`
      SELECT name FROM sqlite_master WHERE type = 'table' AND name = ${table}
    `.pipe(Effect.map((rows) => rows.length > 0));

  for (const [table, column] of JSON_COLUMNS) {
    if (!(yield* exists(table))) continue;
    for (const [from, to] of RENAMED_KEYS) {
      // The text test is the cheap filter; only rows that may name the key are parsed.
      yield* sql.unsafe(
        `UPDATE "${table}"
         SET "${column}" = json_remove(json_set("${column}", '$.${to}', json_extract("${column}", '$.${from}')), '$.${from}')
         WHERE "${column}" LIKE '%"${from}"%'
           AND json_valid("${column}")
           AND json_type("${column}", '$.${from}') IS NOT NULL`,
      );
    }
  }

  if (yield* exists("orchestration_command_receipts")) {
    for (const [from, to] of RENAMED_COMMAND_TYPES) {
      yield* sql`
        UPDATE orchestration_command_receipts SET command_type = ${to} WHERE command_type = ${from}
      `;
    }
  }
});
