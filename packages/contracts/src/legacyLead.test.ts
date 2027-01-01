import { describe, expect, it } from "vite-plus/test";
import * as Schema from "effect/Schema";

import {
  upgradeLegacyLeadCommand,
  upgradeLegacyLeadStartFlag,
  upgradeLegacyLeadStartFlagIn,
  upgradeLegacyLeadSettings,
  withLegacyLeadNames,
} from "./legacyLead.ts";
import { ExecutionEnvironmentCapabilities } from "./environment.ts";
import { OrchestrationV2Command } from "./orchestrationV2.ts";
import { OrchestratorMcpThreadImportInput } from "./orchestratorMcp.ts";
import { ClientServerSettingsPatch, ServerSettings } from "./settings.ts";

const decodeCommand = Schema.decodeUnknownSync(
  withLegacyLeadNames(OrchestrationV2Command, upgradeLegacyLeadCommand),
);
const decodePatch = Schema.decodeUnknownSync(
  withLegacyLeadNames(ClientServerSettingsPatch, upgradeLegacyLeadSettings),
);

const base = { commandId: "command:1", threadId: "thread:1" };

describe("commands an older client or outbox sends", () => {
  it("reads thread.lead.set as thread.captain.set", () => {
    expect(upgradeLegacyLeadCommand({ ...base, type: "thread.lead.set", lead: true })).toEqual({
      ...base,
      type: "thread.captain.set",
      captain: true,
    });
    expect(decodeCommand({ ...base, type: "thread.lead.set", lead: false })).toMatchObject({
      type: "thread.captain.set",
      captain: false,
    });
  });

  it("reads thread.lead.assign with its three renamed fields", () => {
    const decoded = decodeCommand({
      ...base,
      type: "thread.lead.assign",
      leadThreadId: "thread:captain",
      expectedLeadThreadId: "thread:old",
      byLead: true,
    });
    expect(decoded).toMatchObject({
      type: "thread.captain.assign",
      captainThreadId: "thread:captain",
      expectedCaptainThreadId: "thread:old",
      byCaptain: true,
    });
    expect(
      decodeCommand({ ...base, type: "thread.lead.assign", leadThreadId: null }),
    ).toMatchObject({ type: "thread.captain.assign", captainThreadId: null });
  });

  it("reads lead: true on a new thread as captain: true", () => {
    const create = upgradeLegacyLeadCommand({
      type: "thread.create",
      lead: true,
      title: "t",
    });
    expect(create).toEqual({ type: "thread.create", captain: true, title: "t" });
  });

  it("leaves current names, other commands and non-objects alone", () => {
    const current = { ...base, type: "thread.captain.set", captain: true };
    expect(upgradeLegacyLeadCommand(current)).toBe(current);
    const other = { ...base, type: "thread.archive" };
    expect(upgradeLegacyLeadCommand(other)).toBe(other);
    expect(upgradeLegacyLeadCommand("thread.lead.set")).toBe("thread.lead.set");
    expect(upgradeLegacyLeadCommand(null)).toBeNull();
  });

  it("keeps the current name when a command carries both", () => {
    expect(upgradeLegacyLeadCommand({ type: "thread.create", lead: false, captain: true })).toEqual(
      { type: "thread.create", captain: true },
    );
  });

  it("does not rename a field that is only data", () => {
    const nested = { ...base, type: "message.dispatch", text: "lead", extra: { lead: true } };
    expect(upgradeLegacyLeadCommand(nested)).toBe(nested);
  });
});

describe("settings an older server file or client holds", () => {
  it("reads leadsEnabled and captainModeEnabled as captainsEnabled, in a file or a patch", () => {
    expect(upgradeLegacyLeadSettings({ leadsEnabled: true, other: 1 })).toEqual({
      captainsEnabled: true,
      other: 1,
    });
    expect(upgradeLegacyLeadSettings({ captainModeEnabled: true })).toEqual({
      captainsEnabled: true,
    });
    expect(decodePatch({ leadsEnabled: true })).toEqual({ captainsEnabled: true });
    expect(decodePatch({ captainModeEnabled: true })).toEqual({ captainsEnabled: true });
    // both old names: the newer one (leadsEnabled) decides
    expect(upgradeLegacyLeadSettings({ captainModeEnabled: true, leadsEnabled: false })).toEqual({
      captainsEnabled: false,
    });
    expect(decodePatch({ captainsEnabled: false })).toEqual({ captainsEnabled: false });
  });

  it("leaves a file without it as it was, and the new key winning over the old", () => {
    const plain = { captainsEnabled: false };
    expect(upgradeLegacyLeadSettings(plain)).toEqual(plain);
    expect(upgradeLegacyLeadSettings({ leadsEnabled: true, captainsEnabled: false })).toEqual({
      captainsEnabled: false,
    });
    expect(upgradeLegacyLeadSettings(7)).toBe(7);
  });
});

const decodeCapabilities = Schema.decodeUnknownSync(ExecutionEnvironmentCapabilities);
const encodeCapabilities = Schema.encodeSync(ExecutionEnvironmentCapabilities);
const decodeSettings = Schema.decodeUnknownSync(ServerSettings);

describe("a server or client from the Lead build, and one from this build", () => {
  it("reads an older server's descriptor, whose Lead or Captain capability this build no longer uses, and keeps the rest", () => {
    const older = decodeCapabilities({
      leads: true,
      captainMode: true,
      peerLinks: true,
      threadGroups: true,
    });
    expect(older.peerLinks).toBe(true);
    expect(older.threadGroups).toBe(true);
    const encoded = encodeCapabilities(older);
    expect("leads" in encoded || "captainMode" in encoded).toBe(false);
  });

  it("reads an older server's settings as Captains off rather than failing", () => {
    expect(decodeSettings({ leadsEnabled: true }).captainsEnabled).toBe(false);
    expect(decodeSettings({}).captainsEnabled).toBe(false);
    expect(decodeSettings({ captainsEnabled: true }).captainsEnabled).toBe(true);
  });
});

describe("what an older build saved for a thread it was about to start", () => {
  it("reads lead: true as captain: true, at the top or one level down", () => {
    expect(upgradeLegacyLeadStartFlag({ text: "x", lead: true })).toEqual({
      text: "x",
      captain: true,
    });
    expect(
      upgradeLegacyLeadStartFlagIn({ text: "x", newChat: { lead: true, branch: null } }, "newChat"),
    ).toEqual({ text: "x", newChat: { captain: true, branch: null } });
  });

  it("leaves the current name, other shapes and other keys alone", () => {
    const current = { text: "x", captain: true };
    expect(upgradeLegacyLeadStartFlag(current)).toBe(current);
    expect(upgradeLegacyLeadStartFlag({ lead: false, captain: true })).toEqual({ captain: true });
    const noChat = { text: "x" };
    expect(upgradeLegacyLeadStartFlagIn(noChat, "newChat")).toBe(noChat);
    expect(upgradeLegacyLeadStartFlagIn("draft", "newChat")).toBe("draft");
  });
});

describe("what a move sends to a peer", () => {
  // A move does not carry a captain's role, so an older peer reads the thread as it is: ordinary. If a role
  // field ever joins the payload, that is a decision about older peers, so it fails here first.
  it("has no captain or lead field", () => {
    const document = JSON.stringify(Schema.toJsonSchemaDocument(OrchestratorMcpThreadImportInput));
    expect(document).toContain("messages");
    expect(document).not.toMatch(/"(captain|lead)[A-Za-z]*"\s*:/i);
  });
});
