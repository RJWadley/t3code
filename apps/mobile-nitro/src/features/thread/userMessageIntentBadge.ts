import type { resolveUserMessageDelivery } from "@t3tools/client-runtime/user-message";
import { msg } from "gt-i18n";

import type { MessageResolver } from "../../i18n/messages.ts";

/** apps/mobile's label beside a user message's time: how it was sent, and whether it arrived. */
export function resolveUserMessageIntentBadge(
  delivery: ReturnType<typeof resolveUserMessageDelivery>,
  m: MessageResolver,
): { readonly label: string | null; readonly problemLabel?: string } | null {
  if (delivery === null) return null;
  switch (delivery.state) {
    case "failed":
      return { label: null, problemLabel: m(msg("Not sent")) };
    case "cancelled":
      return { label: null, problemLabel: m(msg({ context: "steer status" })`Cancelled`) };
    case "unread":
      return { label: m(msg("Waiting to be read")) };
  }
}
