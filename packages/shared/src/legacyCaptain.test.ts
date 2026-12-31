import { describe, expect, it } from "vite-plus/test";

import { parseLeadCommand } from "./composerTrigger.ts";
import { isLeadMovedMessageId, isLeadRoleItemId } from "./legacyCaptain.ts";
import { resolveT3McpToolPresentation } from "./t3McpToolPresentation.ts";

describe("what a database from the Captain build still holds", () => {
  it("recognizes a role marker under either name", () => {
    expect(isLeadRoleItemId("turn-item:lead-role:command:1")).toBe(true);
    expect(isLeadRoleItemId("turn-item:captain-role:command:1")).toBe(true);
    expect(isLeadRoleItemId("turn-item:lead-said:message:1")).toBe(false);
    expect(isLeadRoleItemId("turn-item:captain-said:message:1")).toBe(false);
  });

  it("recognizes the message that wakes a lead for moved threads under either name", () => {
    expect(isLeadMovedMessageId("message:lead-moved:event:1")).toBe(true);
    expect(isLeadMovedMessageId("message:captain-moved:event:1")).toBe(true);
    expect(isLeadMovedMessageId("message:lead-unanswered:run:1")).toBe(false);
  });

  it("still takes /captain for /lead", () => {
    expect(parseLeadCommand("/lead ship it")).toEqual({ prompt: "ship it" });
    expect(parseLeadCommand("/captain ship it")).toEqual({ prompt: "ship it" });
    expect(parseLeadCommand("/Captain")).toEqual({ prompt: "" });
    expect(parseLeadCommand("/captains")).toBeNull();
    expect(parseLeadCommand("not /captain")).toBeNull();
  });

  it("presents a transcript's old tool names as it did", () => {
    expect(resolveT3McpToolPresentation("mcp__t3-code__t3_captain_thread")).toEqual(
      resolveT3McpToolPresentation("mcp__t3-code__t3_lead_thread"),
    );
    expect(resolveT3McpToolPresentation("mcp__t3-code__t3_captain_thread_give_back")).toEqual(
      resolveT3McpToolPresentation("mcp__t3-code__t3_lead_thread_give_back"),
    );
  });
});
