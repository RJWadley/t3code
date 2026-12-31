import { assert, describe, it } from "@effect/vitest";
import * as McpSchema from "effect/ai/McpSchema";
import * as Context from "effect/Context";
import * as Schema from "effect/Schema";

import { LEAD_TOOLS, LEGACY_LEAD_CALLS } from "./leadTools.ts";
import * as McpInvocationContext from "./McpInvocationContext.ts";
import { ThreadToolkit } from "./toolkits/thread/tools.ts";

// A provider session can keep the tool list it fetched before the rename, so a lead may still call
// `t3_captain_thread`. It must work like `t3_lead_thread` and never be offered to anyone.
describe("the tool name leads had while they were captains", () => {
  const tools = ThreadToolkit.tools as unknown as Record<
    string,
    { readonly parametersSchema: Schema.Top; readonly annotations: Context.Context<never> }
  >;
  const current = tools.t3_lead_thread!;
  const legacy = tools.t3_captain_thread!;

  it("takes the same input as the tool it stands for", () => {
    assert.isDefined(current);
    assert.isDefined(legacy);
    assert.deepStrictEqual(
      Schema.toJsonSchemaDocument(legacy.parametersSchema),
      Schema.toJsonSchemaDocument(current.parametersSchema),
    );
  });

  it("is enabled only for a lead, as the tool it stands for is", () => {
    const enabledWhen = (annotations: Context.Context<never>) =>
      Context.getOrUndefined(annotations, McpSchema.EnabledWhen);
    assert.strictEqual(enabledWhen(legacy.annotations), McpInvocationContext.leadsOnly);
    assert.strictEqual(enabledWhen(legacy.annotations), enabledWhen(current.annotations));
  });

  it("is callable by a lead but is not on its list", () => {
    assert.isTrue(LEGACY_LEAD_CALLS.has("t3_captain_thread"));
    assert.isFalse(LEAD_TOOLS.has("t3_captain_thread"));
    assert.isTrue(LEAD_TOOLS.has("t3_lead_thread"));
  });

  it("names only tools the server serves", () => {
    for (const name of LEGACY_LEAD_CALLS) {
      assert.isDefined(
        (ThreadToolkit.tools as Record<string, unknown>)[name],
        `${name} is allowed for a lead but no toolkit serves it`,
      );
    }
  });
});
