import { assert, describe, it } from "@effect/vitest";
import { MessageId } from "@t3tools/contracts/baseSchemas";
import * as Effect from "effect/Effect";

import * as ContextMilestoneService from "../src/orchestration-v2/ContextMilestoneService.ts";
import { Provider, Story, Thread } from "../testkit/story/Story.ts";

const MAX = 1_000_000;
const serverWorkers = [
  ContextMilestoneService.make.pipe(Effect.flatMap((service) => service.start())),
];

describe("Spec: Context milestone reminders", () => {
  const story = Story.make({
    name: "context-milestones",
    settings: { contextMilestoneRemindersEnabled: true },
    serverWorkers,
  });
  const worker = Thread.ref("worker");
  // The server commits running-turn usage at most every 10 seconds.
  const reading = (usedTokens: number, maxTokens = MAX) => [
    Story.emit(Provider.turnUsage(worker, { usedTokens, maxTokens })),
    Story.advance("10 seconds"),
  ];
  const sentReminders = (count: number) =>
    Story.projection(worker, (projection) => {
      assert.lengthOf(
        projection.messages.filter(
          (message) =>
            message.notification?.source.kind === "system" &&
            message.notification.source.contextMilestone !== undefined,
        ),
        count,
      );
    });
  // The exact words the agent is sent, by milestone: pacing below 85%, then compaction advice.
  const escape = (text: string) => text.replace(/[.*+?^${}()|[\]\\"]/g, "\\$&");
  const reminderTails = {
    50: "This is only for your own pacing: judge how your progress compares with the work still ahead, and keep working as you are. Nothing needs to change and there is nothing to report to the user. Do not rush or cut scope.",
    70: "Use the room that remains: weigh what is done against what is left, and plan your next steps around it. Nothing needs to change and there is nothing to report to the user. Do not rush or cut scope; keep working.",
    85: 'Plan to compact soon. At a natural breakpoint, call t3_thread_compact with action "keep_working" to compact when this turn ends and resume unfinished work, or "after_turn" to compact and stop, then end the turn with a brief checkpoint naming the next step. Until then, keep working normally.',
    95: 'Compact before any further substantial work: at the nearest breakpoint, call t3_thread_compact with action "keep_working" to compact when this turn ends and resume unfinished work, or "after_turn" to compact and stop. Then end the turn with a brief checkpoint naming the next step. If you are already writing your final answer, finish it first; compaction never happens mid-turn.',
  } as const;
  const reminder = (percent: number, used: string, budget = "1,000,000") => {
    const tier = percent >= 95 ? 95 : percent >= 85 ? 85 : percent >= 70 ? 70 : 50;
    const left = (
      Number(budget.replaceAll(",", "")) - Number(used.replaceAll(",", ""))
    ).toLocaleString("en-US");
    return Story.call(Provider.steerTurn, {
      threadId: worker,
      text: new RegExp(
        `^${escape(
          `[context-monitor] Context is at ${percent}% of the context budget (${used} of ${budget} tokens), so about ${left} tokens remain. ${reminderTails[tier]}`,
        )}$`,
      ),
    });
  };
  const delivered = [
    Story.succeed(Provider.steerTurn),
    Story.emit(Provider.steerUpdated(worker, { status: "completed" })),
  ];

  it.effect("steers only the highest crossed milestone into the live turn, once", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      reading(499_999),
      sentReminders(0),
      // 50, 70, 85 and 95% were all crossed at once: one message, for the highest.
      reading(960_000),
      reminder(96, "960,000"),
      delivered,
      sentReminders(1),
      Story.projection(worker, (projection) => {
        const message = projection.messages.find((item) => item.notification !== undefined);
        assert.strictEqual(message?.createdBy, "agent");
        assert.strictEqual(message?.creationSource, "server");
        assert.deepStrictEqual(
          message?.notification?.source.kind === "system"
            ? message.notification.source.contextMilestone
            : undefined,
          { tier: 95, percent: 96, usedTokens: 960_000, budgetTokens: MAX },
        );
        // A reminder joins the running turn; it never starts or queues another.
        assert.lengthOf(projection.runs, 1);
      }),
      // The same milestone is never repeated, however usage moves within it.
      reading(965_000),
      reading(990_000),
      sentReminders(1),
      Story.emit(Provider.turnCompleted(worker)),
      Story.runs(worker, ["completed"]),
    ),
  );

  it.effect("reminds each higher milestone once as usage climbs", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      reading(500_000),
      reminder(50, "500,000"),
      delivered,
      reading(520_000),
      reading(720_000),
      reminder(72, "720,000"),
      delivered,
      reading(870_000),
      reminder(87, "870,000"),
      delivered,
      reading(900_000),
      sentReminders(3),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("changes its words exactly at 50, 70, 85 and 95%, and never sends one twice", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      reading(499_999),
      sentReminders(0),
      reading(500_000),
      reminder(50, "500,000"),
      delivered,
      reading(699_999),
      sentReminders(1),
      reading(700_000),
      reminder(70, "700,000"),
      delivered,
      reading(849_999),
      sentReminders(2),
      reading(850_000),
      reminder(85, "850,000"),
      delivered,
      reading(949_999),
      sentReminders(3),
      reading(950_000),
      reminder(95, "950,000"),
      delivered,
      reading(990_000),
      sentReminders(4),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("sends the words of the highest milestone when usage jumps past several", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      // Past 50 and 70 at once: one pacing message, with the room that is really left.
      reading(780_000),
      reminder(78, "780,000"),
      delivered,
      sentReminders(1),
      reading(800_000),
      sentReminders(1),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("does not repeat a reminder after a small dip and recovery", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      reading(720_000),
      reminder(72, "720,000"),
      delivered,
      reading(690_000),
      reading(721_000),
      sentReminders(1),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("starts over after usage drops sharply, as after a compaction", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      reading(960_000),
      reminder(96, "960,000"),
      delivered,
      reading(120_000),
      sentReminders(1),
      reading(520_000),
      reminder(52, "520,000"),
      delivered,
      sentReminders(2),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("ignores the reading that lags a finished compaction, then reminds again", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      reading(960_000),
      reminder(96, "960,000"),
      delivered,
      Story.emit(
        Provider.turnItem(worker, {
          type: "compaction",
          id: "compaction-1",
          status: "completed",
          driver: null,
        }),
      ),
      // The provider still reports the pre-compaction reading, then the compacted one.
      reading(965_000),
      sentReminders(1),
      reading(150_000),
      sentReminders(1),
      reading(520_000),
      reminder(52, "520,000"),
      delivered,
      sentReminders(2),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("sends nothing while a question waits for the user", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      Story.emit(
        Provider.userInputRequest(worker, {
          id: "question",
          questions: [{ id: "q", header: "Confirm", question: "Continue?", options: [] }],
        }),
      ),
      reading(960_000),
      sentReminders(0),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("leaves a slash-command turn alone", () =>
    story(
      Story.runningTurn(worker, "/review the diff"),
      reading(960_000),
      sentReminders(0),
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("measures a threshold against its own size, not the window", () => {
    const threshold = Story.make({
      name: "context-milestones-threshold",
      settings: { contextMilestoneRemindersEnabled: true },
      serverWorkers,
    });
    return threshold(
      Story.runningTurn(worker, "build the feature"),
      // 90% of a 400,000-token compaction threshold is only 36% of the window.
      Story.emit(
        Provider.turnUsage(worker, {
          usedTokens: 360_000,
          maxTokens: MAX,
          autoCompactThreshold: 400_000,
        }),
      ),
      Story.advance("10 seconds"),
      reminder(90, "360,000", "400,000"),
      Story.succeed(Provider.steerTurn),
      Story.emit(Provider.steerUpdated(worker, { status: "completed" })),
      Story.emit(Provider.turnCompleted(worker)),
    );
  });

  it.effect("measures the Codex effective window against 244,800 tokens", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      // 47% of 258,400, but under the first milestone of 244,800.
      reading(122_000, 258_400),
      sentReminders(0),
      reading(122_400, 258_400),
      reminder(50, "122,400", "244,800"),
      delivered,
      Story.emit(Provider.turnCompleted(worker)),
    ),
  );

  it.effect("sends nothing unless the setting is on", () => {
    const off = Story.make({
      name: "context-milestones-off",
      serverWorkers,
    });
    return off(
      Story.runningTurn(worker, "build the feature"),
      reading(960_000),
      sentReminders(0),
      Story.emit(Provider.turnCompleted(worker)),
    );
  });

  it.effect("drops a reminder the provider cannot take live instead of queuing a turn", () => {
    const queueOnly = Story.make({
      name: "context-milestones-queue-only",
      settings: { contextMilestoneRemindersEnabled: true },
      serverWorkers,
      providers: {
        codex: {
          driver: "codex",
          capabilities: { turns: { supportsActiveSteering: false, supportsQueuedMessages: true } },
        },
      },
    });
    return queueOnly(
      Story.runningTurn(worker, "build the feature"),
      reading(960_000),
      sentReminders(0),
      Story.projection(worker, (projection) => {
        assert.lengthOf(projection.runs, 1);
      }),
      Story.emit(Provider.turnCompleted(worker)),
      Story.runs(worker, ["completed"]),
    );
  });

  it.effect("ignores drivers that do not report a usable budget", () => {
    const other = Story.make({
      name: "context-milestones-other-driver",
      settings: { contextMilestoneRemindersEnabled: true },
      serverWorkers,
      providers: { cursor: { driver: "cursor" } },
    });
    return other(
      Story.runningTurn(worker, "build the feature"),
      reading(960_000),
      sentReminders(0),
      Story.emit(Provider.turnCompleted(worker)),
    );
  });

  it.effect("reminds a delegated child on its own and leaves its parent alone", () => {
    const parent = Thread.ref("parent");
    const child = Thread.ref("child");
    const reminded = (thread: typeof parent) =>
      Story.projection(thread, (projection) => {
        const count = projection.messages.filter(
          (message) =>
            message.notification?.source.kind === "system" &&
            message.notification.source.contextMilestone !== undefined,
        ).length;
        assert.strictEqual(count, thread === child ? 1 : 0);
      });
    return story(
      Story.runningTurn(parent, "delegate the build"),
      Story.when(Thread.delegate(parent, "build it", { as: child })),
      Story.turnStarts(child),
      Story.emit(Provider.turnUsage(child, { usedTokens: 870_000, maxTokens: MAX })),
      Story.advance("10 seconds"),
      Story.call(Provider.steerTurn, {
        threadId: child,
        text: /^\[context-monitor\] Context is at 87% of the context budget \(870,000 of 1,000,000 tokens\)/,
      }),
      Story.succeed(Provider.steerTurn),
      Story.emit(Provider.steerUpdated(child, { status: "completed" })),
      reminded(child),
      reminded(parent),
      Story.emit(Provider.turnCompleted(parent)),
    );
  });

  describe("while the model is writing", () => {
    // A steer restarts the response in progress, which cut off a Codex final answer mid-sentence.
    // `paragraph` streaming commits text as it is written; the server's default `turn` mode
    // commits none, so the Codex adapter's own check (CodexAdapter.test.ts) is what covers it.
    const streamed = Story.make({
      name: "context-milestones-writing",
      settings: { contextMilestoneRemindersEnabled: true },
      responseStreamingMode: "paragraph",
      serverWorkers,
    });
    const message = (
      id: string,
      state: { readonly streaming: boolean; readonly phase: "commentary" | "final_answer" },
    ) => {
      const item = Provider.turnItem(worker, {
        type: "assistant_message",
        id,
        messageId: MessageId.make(`message:${id}`),
        status: state.streaming ? "running" : "completed",
        streaming: state.streaming,
        phase: state.phase,
        text: "Google Messages implements",
        attachments: [],
      });
      // Streaming text is coalesced on the clock, so the step advances it instead of awaiting.
      return [
        Story.emit({
          ...item,
          build: (turn, ctx) =>
            Effect.map(item.build(turn, ctx), ({ ingested: _ingested, ...built }) => built),
        }),
        Story.advance("10 seconds"),
      ];
    };
    const noSteerOrNewTurn = Story.projection(worker, (projection) => {
      assert.lengthOf(projection.runs, 1);
    });

    it.effect("never steers into a final answer being written, nor after it, nor queues one", () =>
      streamed(
        Story.runningTurn(worker, "research it"),
        message("final", { streaming: true, phase: "final_answer" }),
        // The usage reading that crosses 70% arrives while the answer streams.
        reading(720_000),
        sentReminders(0),
        noSteerOrNewTurn,
        message("final", { streaming: false, phase: "final_answer" }),
        reading(730_000),
        sentReminders(0),
        Story.emit(Provider.turnCompleted(worker)),
        // The turn ended with no queued stale nudge and no new turn.
        Story.runs(worker, ["completed"]),
        sentReminders(0),
      ),
    );

    it.effect("refuses a reminder sent while the final answer streams: the send-time race", () =>
      streamed(
        Story.runningTurn(worker, "research it"),
        message("final", { streaming: true, phase: "final_answer" }),
        Story.when(Thread.contextReminder(worker)),
        Story.rejected("OrchestratorDispatchError", /only joins the live turn/),
        noSteerOrNewTurn,
        sentReminders(0),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed"]),
      ),
    );

    it.effect("waits out a commentary message, then delivers once, between messages", () =>
      streamed(
        Story.runningTurn(worker, "research it"),
        message("commentary", { streaming: true, phase: "commentary" }),
        reading(720_000),
        sentReminders(0),
        // The message finishes and the model goes back to work: the next reading delivers it.
        message("commentary", { streaming: false, phase: "commentary" }),
        reading(730_000),
        reminder(73, "730,000"),
        delivered,
        sentReminders(1),
        reading(740_000),
        sentReminders(1),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed"]),
      ),
    );

    it.effect("holds a user's steer until the final answer being written has ended", () =>
      streamed(
        Story.runningTurn(worker, "research it"),
        message("final", { streaming: true, phase: "final_answer" }),
        Story.when(Thread.steer(worker, "also check the Wear flags")),
        Story.runs(worker, ["running", "queued"]),
        Story.emit(Provider.turnCompleted(worker)),
        Story.turnStarts(worker, "also check the Wear flags"),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed", "completed"]),
      ),
    );
  });

  describe("when only the adapter knows an answer is being written (turn mode)", () => {
    // The default `turn` streaming mode commits no answer text, so the server's own look finds
    // nothing; only the adapter's live state can hold a reminder back.
    const notices = (count: number) =>
      Story.projection(worker, (projection) => {
        assert.lengthOf(
          projection.turnItems.filter((item) => item.type === "notification"),
          count,
        );
      });

    it.effect("refuses before committing anything, then delivers once when the answer ends", () =>
      story(
        Story.runningTurn(worker, "research it"),
        Story.emit(Provider.answerWriting(worker, true)),
        reading(960_000),
        // No notice, no steer, no queued turn: the refusal happens before anything is stored.
        sentReminders(0),
        notices(0),
        Story.projection(worker, (projection) => {
          assert.lengthOf(projection.runs, 1);
        }),
        Story.emit(Provider.answerWriting(worker, false)),
        Story.advance("30 seconds"),
        reading(970_000),
        reminder(97, "970,000"),
        delivered,
        sentReminders(1),
        notices(1),
        reading(980_000),
        sentReminders(1),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed"]),
      ),
    );

    it.effect("a decline after the check says so instead of claiming delivery", () =>
      story(
        Story.runningTurn(worker, "research it"),
        // The answer starts after the check passed and before the provider takes the steer.
        Story.when(Thread.contextReminder(worker)),
        Story.call(Provider.steerTurn, { threadId: worker, text: /^\[context-monitor\]/ }),
        Story.fail(Provider.steerTurn, Provider.steerDeclined()),
        Story.projection(worker, (projection) => {
          const [notice, ...others] = projection.turnItems.filter(
            (item) => item.type === "notification",
          );
          assert.lengthOf(others, 0);
          assert.strictEqual(notice?.status, "cancelled");
          assert.strictEqual(
            notice?.type === "notification" ? notice.summary : undefined,
            "Context reminder not delivered",
          );
          // Dropped, not sent again as a turn of its own.
          assert.lengthOf(projection.runs, 1);
        }),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed"]),
      ),
    );

    it.effect("holds a user's steer too, until the answer ends", () =>
      story(
        Story.runningTurn(worker, "research it"),
        Story.emit(Provider.answerWriting(worker, true)),
        Story.when(Thread.steer(worker, "also check the Wear flags")),
        Story.runs(worker, ["running", "queued"]),
        Story.emit(Provider.turnCompleted(worker)),
        Story.turnStarts(worker, "also check the Wear flags"),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed", "completed"]),
      ),
    );
  });

  describe("captains", () => {
    const captainStory = Story.make({
      name: "context-milestones-captain",
      settings: { contextMilestoneRemindersEnabled: true, captainsEnabled: true },
      serverWorkers,
    });
    it.effect("reminds a captain through its agent channel, never as a user message", () =>
      captainStory(
        Story.runningTurn(worker, "set up"),
        Story.emit(Provider.turnCompleted(worker)),
        Story.when(Thread.captain(worker, true)),
        Story.call(Provider.unloadThread, { threadId: worker }),
        Story.succeed(Provider.unloadThread),
        Story.when(Thread.queue(worker, "run the release")),
        Story.turnStarts(worker, /^run the release\n\n\[T3 Code: you are the captain/),
        reading(960_000),
        // The captain's brief rides along with every message it hears, reminders included.
        Story.call(Provider.steerTurn, {
          threadId: worker,
          text: /^\[context-monitor\] Context is at 96%[\s\S]*\[T3 Code: you are the captain; never do work yourself\. Call `message_user` only when a request finishes/,
        }),
        Story.succeed(Provider.steerTurn),
        Story.emit(Provider.steerUpdated(worker, { status: "completed" })),
        Story.projection(worker, (projection) => {
          const message = projection.messages.find((item) => item.notification !== undefined);
          assert.strictEqual(message?.createdBy, "agent");
          // The captain is not asked to reply to a reminder.
          assert.isFalse(
            projection.turnItems.some(
              (item) => item.type === "user_message" && item.text.includes("[context-monitor]"),
            ),
          );
        }),
        Story.emit(Provider.turnCompleted(worker)),
      ),
    );
  });
});
