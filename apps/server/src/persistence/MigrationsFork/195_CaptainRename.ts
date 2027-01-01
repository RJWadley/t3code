import * as Effect from "effect/Effect";
import * as SqlClient from "effect/sql/SqlClient";

// T3 Leads became T3 Captains again. Renames back what 194 stored under the lead names: a thread's
// `lead` and `leadEndedAt`, a marker's `leadThread` (top-level keys only), and the receipts' command
// types. Ids that say "lead" stay identifiers; legacyLead.ts in packages/shared reads both prefixes.

const RENAMED_KEYS = [
  ["lead", "captain"],
  ["leadEndedAt", "captainEndedAt"],
  ["leadThread", "captainThread"],
] as const;

const RENAMED_COMMAND_TYPES = [
  ["thread.lead.set", "thread.captain.set"],
  ["thread.lead.assign", "thread.captain.assign"],
  ["lead_question.record", "captain_question.record"],
  ["lead_status.record", "captain_status.record"],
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
