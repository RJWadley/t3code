import * as Schema from "effect/Schema";
import * as SchemaGetter from "effect/SchemaGetter";

/**
 * Names this fork shipped while T3 Captains was called Lead mode, read from older peers and files.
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
export function upgradeLegacyLeadCommand(raw: unknown): unknown {
  if (!isObject(raw)) return raw;
  switch (raw.type) {
    case "thread.lead.set":
      return renameKeys({ ...raw, type: "thread.captain.set" }, [["lead", "captain"]]);
    case "thread.lead.assign":
      return renameKeys({ ...raw, type: "thread.captain.assign" }, [
        ["leadThreadId", "captainThreadId"],
        ["expectedLeadThreadId", "expectedCaptainThreadId"],
        ["byLead", "byCaptain"],
      ]);
    case "thread.create":
      return renameKeys(raw, [["lead", "captain"]]);
    default:
      return raw;
  }
}

/** Settings as the file or an older client's patch holds them: one flat record. */
export function upgradeLegacyLeadSettings(raw: unknown): unknown {
  return isObject(raw)
    ? renameKeys(raw, [
        ["leadsEnabled", "captainsEnabled"],
        ["captainModeEnabled", "captainsEnabled"],
      ])
    : raw;
}

/**
 * A managed policy written under an older name of the setting (`leadsEnabled` while captains were
 * leads, `captainModeEnabled` before that): its entry is `captainsEnabled`, with the value and lock
 * it had. Without this the policy would name a setting this build cannot manage.
 */
export function upgradeLegacyLeadPolicySettings<Entry>(
  settings: Readonly<Record<string, Entry>> | undefined,
): Readonly<Record<string, Entry>> | undefined {
  if (settings === undefined) return settings;
  const { leadsEnabled, captainModeEnabled, ...rest } = settings;
  const older = leadsEnabled ?? captainModeEnabled;
  if (leadsEnabled === undefined && captainModeEnabled === undefined) return settings;
  return "captainsEnabled" in rest || older === undefined
    ? rest
    : { ...rest, captainsEnabled: older };
}

/** A saved draft or queued message that starts a thread: `lead: true` is `captain: true`. */
export function upgradeLegacyLeadStartFlag(raw: unknown): unknown {
  return isObject(raw) ? renameKeys(raw, [["lead", "captain"]]) : raw;
}

/** The same, for the start flag held one level down under `key`. */
export function upgradeLegacyLeadStartFlagIn(raw: unknown, key: string): unknown {
  if (!isObject(raw) || !isObject(raw[key])) return raw;
  return { ...raw, [key]: upgradeLegacyLeadStartFlag(raw[key]) };
}

// `toCodecJson` turns `Schema.Unknown` into a recursive JSON check of the whole tree.
const ParsedJson = Schema.declare((_: unknown): _ is unknown => true, {
  toCodecJson: () => undefined,
});

/**
 * Reads what an older peer sends in its old names, then decodes with `schema`. Encoding is untouched,
 * so what this build sends is always in the current names.
 */
export const withLegacyLeadNames = <S extends Schema.Top>(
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
