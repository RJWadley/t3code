import { CAPTAIN_ROLE_ITEM_PREFIX } from "./toolOutput.ts";

/**
 * Ids this fork wrote while T3 Captains was called Lead mode. They are identifiers, so stored rows keep
 * them; the code that looks for a kind of id by its prefix has to know both. Fork-owned.
 */
const LEGACY_LEAD_ROLE_ITEM_PREFIX = "turn-item:lead-role:";
const LEGACY_LEAD_MOVED_MESSAGE_PREFIX = "message:lead-moved:";
const CAPTAIN_MOVED_MESSAGE_PREFIX = "message:captain-moved:";

/** The timeline marker for a thread that became, or stopped being, a captain. */
export const isCaptainRoleItemId = (id: string): boolean =>
  id.startsWith(CAPTAIN_ROLE_ITEM_PREFIX) || id.startsWith(LEGACY_LEAD_ROLE_ITEM_PREFIX);

/** The message that wakes a captain for a thread that moved to it. */
export const isCaptainMovedMessageId = (id: string): boolean =>
  id.startsWith(CAPTAIN_MOVED_MESSAGE_PREFIX) || id.startsWith(LEGACY_LEAD_MOVED_MESSAGE_PREFIX);
