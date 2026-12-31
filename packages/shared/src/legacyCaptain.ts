import { LEAD_ROLE_ITEM_PREFIX } from "./toolOutput.ts";

/**
 * Ids this fork wrote while T3 Leads was called Captain mode. They are identifiers, so stored rows keep
 * them; the code that looks for a kind of id by its prefix has to know both. Fork-owned.
 */
const LEGACY_CAPTAIN_ROLE_ITEM_PREFIX = "turn-item:captain-role:";
const LEGACY_CAPTAIN_MOVED_MESSAGE_PREFIX = "message:captain-moved:";
const LEAD_MOVED_MESSAGE_PREFIX = "message:lead-moved:";

/** The timeline marker for a thread that became, or stopped being, a lead. */
export const isLeadRoleItemId = (id: string): boolean =>
  id.startsWith(LEAD_ROLE_ITEM_PREFIX) || id.startsWith(LEGACY_CAPTAIN_ROLE_ITEM_PREFIX);

/** The message that wakes a lead for a thread that moved to it. */
export const isLeadMovedMessageId = (id: string): boolean =>
  id.startsWith(LEAD_MOVED_MESSAGE_PREFIX) || id.startsWith(LEGACY_CAPTAIN_MOVED_MESSAGE_PREFIX);
