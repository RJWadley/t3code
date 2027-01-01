import { describe, expect, it } from "vite-plus/test";

import { parseCaptainCommand } from "./composerTrigger.ts";
import { isCaptainMovedMessageId, isCaptainRoleItemId } from "./legacyLead.ts";
import { resolveT3McpToolPresentation } from "./t3McpToolPresentation.ts";

describe("what a database from the Lead build still holds", () => {
  it("recognizes a role marker under either name", () => {
    expect(isCaptainRoleItemId("turn-item:captain-role:command:1")).toBe(true);
    expect(isCaptainRoleItemId("turn-item:lead-role:command:1")).toBe(true);
    expect(isCaptainRoleItemId("turn-item:captain-said:message:1")).toBe(false);
    expect(isCaptainRoleItemId("turn-item:lead-said:message:1")).toBe(false);
  });

  it("recognizes the message that wakes a captain for moved threads under either name", () => {
    expect(isCaptainMovedMessageId("message:captain-moved:event:1")).toBe(true);
    expect(isCaptainMovedMessageId("message:lead-moved:event:1")).toBe(true);
    expect(isCaptainMovedMessageId("message:captain-unanswered:run:1")).toBe(false);
  });

  it("still takes /lead for /captain", () => {
    expect(parseCaptainCommand("/captain ship it")).toEqual({ prompt: "ship it" });
    expect(parseCaptainCommand("/lead ship it")).toEqual({ prompt: "ship it" });
    expect(parseCaptainCommand("/Lead")).toEqual({ prompt: "" });
    expect(parseCaptainCommand("/leads")).toBeNull();
    expect(parseCaptainCommand("not /lead")).toBeNull();
  });

  it("presents a transcript's old tool names as it did", () => {
    expect(resolveT3McpToolPresentation("mcp__t3-code__t3_lead_thread")).toEqual(
      resolveT3McpToolPresentation("mcp__t3-code__t3_captain_thread"),
    );
    expect(resolveT3McpToolPresentation("mcp__t3-code__t3_lead_thread_give_back")).toEqual(
      resolveT3McpToolPresentation("mcp__t3-code__t3_captain_thread_give_back"),
    );
  });
});
