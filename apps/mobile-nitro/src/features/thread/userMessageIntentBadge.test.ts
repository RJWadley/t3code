import { mSource } from "gt-i18n";
import { describe, expect, it } from "vite-plus/test";

import { resolveUserMessageIntentBadge } from "./userMessageIntentBadge.ts";

const m = mSource;
const delivery = (state: "unread" | "cancelled" | "failed") => ({ isSteer: true, state }) as const;

describe("resolveUserMessageIntentBadge", () => {
  it("has no badge for a delivered steer", () => {
    expect(resolveUserMessageIntentBadge(null, m)).toBeNull();
  });

  it("never names the steer, and keeps what a reader still needs", () => {
    const badges = (["unread", "cancelled", "failed"] as const).map((state) =>
      resolveUserMessageIntentBadge(delivery(state), m),
    );
    expect(badges.map((badge) => badge?.label)).toEqual(["Waiting to be read", null, null]);
    expect(badges.map((badge) => badge?.problemLabel)).toEqual([
      undefined,
      "Cancelled",
      "Not sent",
    ]);
    expect(JSON.stringify(badges)).not.toMatch(/steer/i);
  });
});
