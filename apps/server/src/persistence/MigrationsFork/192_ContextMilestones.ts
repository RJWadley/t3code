import * as Effect from "effect/Effect";
import * as SqlClient from "effect/sql/SqlClient";

// What each thread was last reminded of, so a restart never repeats a context milestone.
export default Effect.gen(function* () {
  const sql = yield* SqlClient.SqlClient;
  yield* sql`
    CREATE TABLE context_milestone_state (
      thread_id TEXT PRIMARY KEY,
      provider_key TEXT NOT NULL,
      compaction_key TEXT NOT NULL,
      tier INTEGER NOT NULL,
      cycle INTEGER NOT NULL,
      high_water INTEGER NOT NULL,
      seen_at INTEGER NOT NULL,
      stale_reading TEXT,
      retry_after INTEGER NOT NULL,
      attempts INTEGER NOT NULL
    )
  `;
});
