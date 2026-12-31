import { describe, expect, it } from "vite-plus/test";
import * as Schema from "effect/Schema";

import {
  upgradeLegacyCaptainCommand,
  upgradeLegacyCaptainStartFlag,
  upgradeLegacyCaptainStartFlagIn,
  upgradeLegacyCaptainSettings,
  withLegacyCaptainNames,
} from "./legacyCaptain.ts";
import { ExecutionEnvironmentCapabilities } from "./environment.ts";
import { OrchestrationV2Command } from "./orchestrationV2.ts";
import { OrchestratorMcpThreadImportInput } from "./orchestratorMcp.ts";
import { ClientServerSettingsPatch, ServerSettings } from "./settings.ts";

const decodeCommand = Schema.decodeUnknownSync(
  withLegacyCaptainNames(OrchestrationV2Command, upgradeLegacyCaptainCommand),
);
const decodePatch = Schema.decodeUnknownSync(
  withLegacyCaptainNames(ClientServerSettingsPatch, upgradeLegacyCaptainSettings),
);

const base = { commandId: "command:1", threadId: "thread:1" };

describe("commands an older client or outbox sends", () => {
  it("reads thread.captain.set as thread.lead.set", () => {
    expect(
      upgradeLegacyCaptainCommand({ ...base, type: "thread.captain.set", captain: true }),
    ).toEqual({
      ...base,
      type: "thread.lead.set",
      lead: true,
    });
    expect(decodeCommand({ ...base, type: "thread.captain.set", captain: false })).toMatchObject({
      type: "thread.lead.set",
      lead: false,
    });
  });

  it("reads thread.captain.assign with its three renamed fields", () => {
    const decoded = decodeCommand({
      ...base,
      type: "thread.captain.assign",
      captainThreadId: "thread:lead",
      expectedCaptainThreadId: "thread:old",
      byCaptain: true,
    });
    expect(decoded).toMatchObject({
      type: "thread.lead.assign",
      leadThreadId: "thread:lead",
      expectedLeadThreadId: "thread:old",
      byLead: true,
    });
    expect(
      decodeCommand({ ...base, type: "thread.captain.assign", captainThreadId: null }),
    ).toMatchObject({ type: "thread.lead.assign", leadThreadId: null });
  });

  it("reads captain: true on a new thread as lead: true", () => {
    const create = upgradeLegacyCaptainCommand({
      type: "thread.create",
      captain: true,
      title: "t",
    });
    expect(create).toEqual({ type: "thread.create", lead: true, title: "t" });
  });

  it("leaves current names, other commands and non-objects alone", () => {
    const current = { ...base, type: "thread.lead.set", lead: true };
    expect(upgradeLegacyCaptainCommand(current)).toBe(current);
    const other = { ...base, type: "thread.archive" };
    expect(upgradeLegacyCaptainCommand(other)).toBe(other);
    expect(upgradeLegacyCaptainCommand("thread.captain.set")).toBe("thread.captain.set");
    expect(upgradeLegacyCaptainCommand(null)).toBeNull();
  });

  it("keeps the current name when a command carries both", () => {
    expect(
      upgradeLegacyCaptainCommand({ type: "thread.create", captain: false, lead: true }),
    ).toEqual({ type: "thread.create", lead: true });
  });

  it("does not rename a field that is only data", () => {
    const nested = { ...base, type: "message.dispatch", text: "captain", extra: { captain: true } };
    expect(upgradeLegacyCaptainCommand(nested)).toBe(nested);
  });
});

describe("settings an older server file or client holds", () => {
  it("reads captainModeEnabled as leadsEnabled, in a file or a patch", () => {
    expect(upgradeLegacyCaptainSettings({ captainModeEnabled: true, other: 1 })).toEqual({
      leadsEnabled: true,
      other: 1,
    });
    expect(decodePatch({ captainModeEnabled: true })).toEqual({ leadsEnabled: true });
    expect(decodePatch({ leadsEnabled: false })).toEqual({ leadsEnabled: false });
  });

  it("leaves a file without it as it was, and the new key winning over the old", () => {
    const plain = { leadsEnabled: false };
    expect(upgradeLegacyCaptainSettings(plain)).toEqual(plain);
    expect(upgradeLegacyCaptainSettings({ captainModeEnabled: true, leadsEnabled: false })).toEqual(
      {
        leadsEnabled: false,
      },
    );
    expect(upgradeLegacyCaptainSettings(7)).toBe(7);
  });
});

const decodeCapabilities = Schema.decodeUnknownSync(ExecutionEnvironmentCapabilities);
const encodeCapabilities = Schema.encodeSync(ExecutionEnvironmentCapabilities);
const decodeSettings = Schema.decodeUnknownSync(ServerSettings);

describe("a server or client from the Captain build, and one from this build", () => {
  it("reads an older server's descriptor as one without Leads and keeps the rest", () => {
    const older = decodeCapabilities({ captainMode: true, peerLinks: true, threadGroups: true });
    expect(older.leads).toBeUndefined();
    expect(older.peerLinks).toBe(true);
    expect(older.threadGroups).toBe(true);
  });

  it("describes itself in its own name only, which an older reader reads as no Captain mode", () => {
    const encoded = encodeCapabilities(decodeCapabilities({ leads: true, peerLinks: true }));
    expect(encoded).toMatchObject({ leads: true, peerLinks: true });
    expect("captainMode" in encoded).toBe(false);
  });

  it("reads an older server's settings as Leads off rather than failing", () => {
    expect(decodeSettings({ captainModeEnabled: true }).leadsEnabled).toBe(false);
    expect(decodeSettings({}).leadsEnabled).toBe(false);
    expect(decodeSettings({ leadsEnabled: true }).leadsEnabled).toBe(true);
  });
});

describe("what an older build saved for a thread it was about to start", () => {
  it("reads captain: true as lead: true, at the top or one level down", () => {
    expect(upgradeLegacyCaptainStartFlag({ text: "x", captain: true })).toEqual({
      text: "x",
      lead: true,
    });
    expect(
      upgradeLegacyCaptainStartFlagIn(
        { text: "x", newChat: { captain: true, branch: null } },
        "newChat",
      ),
    ).toEqual({ text: "x", newChat: { lead: true, branch: null } });
  });

  it("leaves the current name, other shapes and other keys alone", () => {
    const current = { text: "x", lead: true };
    expect(upgradeLegacyCaptainStartFlag(current)).toBe(current);
    expect(upgradeLegacyCaptainStartFlag({ captain: false, lead: true })).toEqual({ lead: true });
    const noChat = { text: "x" };
    expect(upgradeLegacyCaptainStartFlagIn(noChat, "newChat")).toBe(noChat);
    expect(upgradeLegacyCaptainStartFlagIn("draft", "newChat")).toBe("draft");
  });
});

describe("what a move sends to a peer", () => {
  // A move does not carry a lead's role, so an older peer reads the thread as it is: ordinary. If a role
  // field ever joins the payload, that is a decision about older peers, so it fails here first.
  it("has no lead or captain field", () => {
    const document = JSON.stringify(Schema.toJsonSchemaDocument(OrchestratorMcpThreadImportInput));
    expect(document).toContain("messages");
    expect(document).not.toMatch(/"(lead|captain)[A-Za-z]*"\s*:/i);
  });
});
