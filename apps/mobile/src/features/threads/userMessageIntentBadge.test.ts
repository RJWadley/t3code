import { describe, expect, it } from "vite-plus/test";

import { resolveUserMessageIntentBadge } from "./userMessageIntentBadge";

const delivery = (state: "unread" | "cancelled" | "failed") => ({ isSteer: true, state }) as const;

describe("resolveUserMessageIntentBadge", () => {
  it("has no badge for a delivered steer, so no label, arrow or separator is drawn", () => {
    expect(resolveUserMessageIntentBadge(null)).toBeNull();
  });

  it("never names the steer, and keeps what a reader still needs", () => {
    const badges = (["unread", "cancelled", "failed"] as const).map((state) =>
      resolveUserMessageIntentBadge(delivery(state)),
    );
    expect(badges.map((badge) => badge?.label ?? null)).toEqual(["Waiting to be read", null, null]);
    expect(badges.map((badge) => badge?.problemLabel)).toEqual([
      undefined,
      "Cancelled",
      "Not sent",
    ]);
    for (const badge of badges) {
      expect(JSON.stringify(badge)).not.toMatch(/steer/i);
      expect(badge?.accessibilityLabel).toBeTruthy();
    }
  });
});
