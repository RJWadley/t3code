import type { resolveUserMessageDelivery } from "@t3tools/client-runtime/user-message";
import { mSource, msg } from "gt-react-native";

import type { MessageResolver } from "../../i18n/messages";

export interface UserMessageIntentBadgePresentation {
  readonly label: string | null;
  readonly problemLabel?: string;
  readonly accessibilityLabel: string;
}

export function resolveUserMessageIntentBadge(
  delivery: ReturnType<typeof resolveUserMessageDelivery>,
  resolve: MessageResolver = mSource,
): UserMessageIntentBadgePresentation | null {
  if (delivery === null) return null;
  switch (delivery.state) {
    case "failed": {
      const notSent = resolve(msg("Not sent"));
      return { label: null, problemLabel: notSent, accessibilityLabel: notSent };
    }
    case "cancelled":
      return {
        label: null,
        problemLabel: resolve(msg({ context: "steer status" })`Cancelled`),
        accessibilityLabel: resolve(
          msg("Stopped before the agent confirmed reading this. It may not have been delivered."),
        ),
      };
    case "unread":
      return {
        label: resolve(msg("Waiting to be read")),
        accessibilityLabel: resolve(
          msg("Waiting for the agent to read this after the running command finishes"),
        ),
      };
  }
}
