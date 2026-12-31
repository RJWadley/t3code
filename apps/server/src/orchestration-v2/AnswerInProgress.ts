/**
 * Whether a steer would cut off the final answer. Only `commentary` is safe to steer through; an
 * unlabeled or partial message still being written may be the answer, so it counts as one.
 */
export function finalAnswerMayBeWriting(
  messages: ReadonlyArray<{
    readonly ordinal: number;
    readonly streaming: boolean;
    readonly status: string;
    readonly phase?: string | undefined;
  }>,
): boolean {
  const latest = messages.reduce<(typeof messages)[number] | undefined>(
    (found, message) => (found === undefined || message.ordinal > found.ordinal ? message : found),
    undefined,
  );
  if (latest === undefined || latest.phase === "commentary") return false;
  return (
    latest.phase === "final_answer" ||
    latest.streaming ||
    latest.status === "pending" ||
    latest.status === "running"
  );
}
