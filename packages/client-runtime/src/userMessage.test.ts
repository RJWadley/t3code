import { describe, expect, it } from "vite-plus/test";

import { GuestMessageId } from "@t3tools/contracts/baseSchemas";
import { ComposerContextId } from "@t3tools/contracts/composerContext";

import {
  resolveUserMessageDelivery,
  resolveUserMessageFileCards,
  resolveUserMessagePresentation,
} from "./userMessage.ts";

describe("resolveUserMessageFileCards", () => {
  const file = {
    type: "file" as const,
    id: "report",
    name: "report.pdf",
    mimeType: "application/pdf",
    sizeBytes: 1024,
  };
  const record = {
    ...file,
    version: 1 as const,
    kind: "file" as const,
    contextId: ComposerContextId.make("report"),
    label: file.name,
    attachmentId: file.id,
  };
  const context = { version: 1 as const, records: [record] };
  const reference = "[report.pdf](t3-context://v1/file/report)";

  it("shows file cards for bare attachments and bound file references", () => {
    for (const text of ["", " \n", reference]) {
      expect(resolveUserMessageFileCards({ text, attachments: [file], context })).toEqual([file]);
    }
    expect(
      resolveUserMessageFileCards({
        text: `${reference}\n${reference}`,
        attachments: [file],
        context,
      }),
    ).toEqual([file]);
  });

  it("keeps words and unavailable or non-file references in the bubble", () => {
    for (const text of [
      `read ${reference}`,
      "[missing.pdf](t3-context://v1/file/missing)",
      "[report.pdf](t3-context://v1/mention/report)",
    ]) {
      expect(resolveUserMessageFileCards({ text, attachments: [file], context })).toBeNull();
    }
    expect(resolveUserMessageFileCards({ text: reference, attachments: [file] })).toBeNull();
    expect(
      resolveUserMessageFileCards({
        text: reference,
        attachments: [file],
        context: {
          version: 1,
          records: [
            {
              version: 1,
              kind: "file",
              contextId: record.contextId,
              label: file.name,
              payload: {},
            },
          ],
        },
      }),
    ).toBeNull();
    expect(
      resolveUserMessageFileCards({
        text: reference,
        attachments: [{ ...file, id: "other" }],
        context,
      }),
    ).toBeNull();
  });
});

describe("resolveUserMessagePresentation", () => {
  it("shows a guest's own words and name, not the attributed text the agent reads", () => {
    expect(
      resolveUserMessagePresentation({
        role: "user",
        createdBy: "user",
        text: "Message from guest Sam, sent by the owner:\n\nWhy?",
        context: {
          guest: {
            guestMessageId: GuestMessageId.make("guest-message:one"),
            name: "Sam",
            text: "Why?",
          },
        },
      }),
    ).toEqual({ text: "Why?", attribution: "guest", scheduledTaskId: undefined, guestName: "Sam" });
  });
});

describe("resolveUserMessageDelivery", () => {
  const steer = (
    status: Parameters<typeof resolveUserMessageDelivery>[0]["status"],
    intent: "steer" | "promoted_queued_to_steer" = "steer",
    continuesSteer = false,
  ) => resolveUserMessageDelivery({ intent, status, continuesSteer });

  it("says nothing about a steer the agent has read, whichever way it was sent", () => {
    for (const intent of ["steer", "promoted_queued_to_steer"] as const) {
      expect(steer("completed", intent)).toBeNull();
      expect(steer(undefined, intent)).toBeNull();
      expect(steer("completed", intent, true)).toBeNull();
    }
    expect(
      resolveUserMessageDelivery({
        intent: "turn_start",
        status: "completed",
        continuesSteer: false,
      }),
    ).toBeNull();
  });

  it("still reports a steer waiting to be read, and one that failed or was cancelled", () => {
    expect(steer("pending")).toEqual({ isSteer: true, state: "unread" });
    expect(steer("cancelled")).toEqual({ isSteer: true, state: "cancelled" });
    expect(steer("failed")).toEqual({ isSteer: true, state: "failed" });
    expect(steer("cancelled", "steer", true)).toEqual({ isSteer: true, state: "cancelled" });
    expect(
      resolveUserMessageDelivery({ intent: "turn_start", status: "failed", continuesSteer: false }),
    ).toEqual({
      isSteer: false,
      state: "failed",
    });
  });
});
