import * as Schema from "effect/Schema";
import * as SchemaGetter from "effect/SchemaGetter";

/**
 * Names this fork shipped while T3 Leads was called Captain mode, read from older peers and files.
 * Fork-owned, so an upstream merge never touches it. It only renames what is read: this build
 * always sends the current names.
 */
type JsonObject = { [key: string]: unknown };

const isObject = (value: unknown): value is JsonObject =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** Renames keys at the top of `record`. A record that already uses the new name keeps its value. */
function renameKeys(record: JsonObject, renames: ReadonlyArray<readonly [string, string]>) {
  if (!renames.some(([from]) => from in record)) return record;
  const next: JsonObject = { ...record };
  for (const [from, to] of renames) {
    if (!(from in next)) continue;
    if (!(to in next)) next[to] = next[from];
    delete next[from];
  }
  return next;
}

/** A command as an older client sends it: the type and the fields its payload names. */
export function upgradeLegacyCaptainCommand(raw: unknown): unknown {
  if (!isObject(raw)) return raw;
  switch (raw.type) {
    case "thread.captain.set":
      return renameKeys({ ...raw, type: "thread.lead.set" }, [["captain", "lead"]]);
    case "thread.captain.assign":
      return renameKeys({ ...raw, type: "thread.lead.assign" }, [
        ["captainThreadId", "leadThreadId"],
        ["expectedCaptainThreadId", "expectedLeadThreadId"],
        ["byCaptain", "byLead"],
      ]);
    case "thread.create":
      return renameKeys(raw, [["captain", "lead"]]);
    default:
      return raw;
  }
}

/** Settings as the file or an older client's patch holds them: one flat record. */
export function upgradeLegacyCaptainSettings(raw: unknown): unknown {
  return isObject(raw) ? renameKeys(raw, [["captainModeEnabled", "leadsEnabled"]]) : raw;
}

/**
 * A managed policy written while leads were captains: its `captainModeEnabled` entry is `leadsEnabled`,
 * with the value and lock it had. Without this the policy would name a setting this build cannot manage.
 */
export function upgradeLegacyCaptainPolicySettings<Entry>(
  settings: Readonly<Record<string, Entry>> | undefined,
): Readonly<Record<string, Entry>> | undefined {
  if (settings === undefined || !("captainModeEnabled" in settings)) return settings;
  const { captainModeEnabled, ...rest } = settings;
  return "leadsEnabled" in rest || captainModeEnabled === undefined
    ? rest
    : { ...rest, leadsEnabled: captainModeEnabled };
}

/** A saved draft or queued message that starts a thread: `captain: true` is `lead: true`. */
export function upgradeLegacyCaptainStartFlag(raw: unknown): unknown {
  return isObject(raw) ? renameKeys(raw, [["captain", "lead"]]) : raw;
}

/** The same, for the start flag held one level down under `key`. */
export function upgradeLegacyCaptainStartFlagIn(raw: unknown, key: string): unknown {
  if (!isObject(raw) || !isObject(raw[key])) return raw;
  return { ...raw, [key]: upgradeLegacyCaptainStartFlag(raw[key]) };
}

// `toCodecJson` turns `Schema.Unknown` into a recursive JSON check of the whole tree.
const ParsedJson = Schema.declare((_: unknown): _ is unknown => true, {
  toCodecJson: () => undefined,
});

/**
 * Reads what an older peer sends in its old names, then decodes with `schema`. Encoding is untouched,
 * so what this build sends is always in the current names.
 */
export const withLegacyCaptainNames = <S extends Schema.Top>(
  schema: S,
  upgrade: (raw: unknown) => unknown,
) => {
  const codec = Schema.toCodecJson(schema);
  type Encoded = typeof codec.Encoded;
  return ParsedJson.pipe(
    Schema.decodeTo(codec, {
      decode: SchemaGetter.transform((raw: unknown): Encoded => upgrade(raw) as Encoded),
      encode: SchemaGetter.transform((encoded: Encoded): unknown => encoded),
    }),
  );
};
