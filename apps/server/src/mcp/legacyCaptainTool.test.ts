import { assert, describe, it } from "@effect/vitest";
import * as McpSchema from "effect/ai/McpSchema";
import * as Context from "effect/Context";
import * as Schema from "effect/Schema";

import { CAPTAIN_TOOLS, LEGACY_CAPTAIN_CALLS } from "./captainTools.ts";
import * as McpInvocationContext from "./McpInvocationContext.ts";
import { ThreadToolkit } from "./toolkits/thread/tools.ts";

// A provider session can keep the tool list it fetched before the rename, so a captain may still call
// `t3_lead_thread`. It must work like `t3_captain_thread` and never be offered to anyone.
describe("the tool name captains had while they were leads", () => {
  const tools = ThreadToolkit.tools as unknown as Record<
    string,
    { readonly parametersSchema: Schema.Top; readonly annotations: Context.Context<never> }
  >;
  const current = tools.t3_captain_thread!;
  const legacy = tools.t3_lead_thread!;

  it("takes the same input as the tool it stands for", () => {
    assert.isDefined(current);
    assert.isDefined(legacy);
    assert.deepStrictEqual(
      Schema.toJsonSchemaDocument(legacy.parametersSchema),
      Schema.toJsonSchemaDocument(current.parametersSchema),
    );
  });

  it("is enabled only for a captain, as the tool it stands for is", () => {
    const enabledWhen = (annotations: Context.Context<never>) =>
      Context.getOrUndefined(annotations, McpSchema.EnabledWhen);
    assert.strictEqual(enabledWhen(legacy.annotations), McpInvocationContext.captainsOnly);
    assert.strictEqual(enabledWhen(legacy.annotations), enabledWhen(current.annotations));
  });

  it("is callable by a captain but is not on its list", () => {
    assert.isTrue(LEGACY_CAPTAIN_CALLS.has("t3_lead_thread"));
    assert.isFalse(CAPTAIN_TOOLS.has("t3_lead_thread"));
    assert.isTrue(CAPTAIN_TOOLS.has("t3_captain_thread"));
  });

  it("names only tools the server serves", () => {
    for (const name of LEGACY_CAPTAIN_CALLS) {
      assert.isDefined(
        (ThreadToolkit.tools as Record<string, unknown>)[name],
        `${name} is allowed for a captain but no toolkit serves it`,
      );
    }
  });
});
