import { assert, describe, it } from "@effect/vitest";
import * as Effect from "effect/Effect";

import * as AgentCompaction from "../src/orchestration-v2/AgentCompaction.ts";
import { Provider, Story, Thread } from "../testkit/story/Story.ts";

describe("Spec: Agent-requested compaction", () => {
  let compaction: AgentCompaction.AgentCompaction;
  const story = Story.make({
    name: "agent-compaction",
    serverWorkers: [
      AgentCompaction.make.pipe(
        Effect.tap((service) =>
          Effect.sync(() => {
            compaction = service;
          }),
        ),
      ),
    ],
  });
  const worker = Thread.ref("worker");
  const results: Array<AgentCompaction.AgentCompactionRequestResult> = [];
  const request = (action: AgentCompaction.AgentCompactionAction) =>
    Story.run(
      `t3_thread_compact ${action}`,
      Effect.suspend(() => compaction.request({ threadId: worker, action })).pipe(
        Effect.tap((result) => Effect.sync(() => results.push(result))),
        Effect.orDie,
      ),
    );
  const lastResult = () => results.at(-1);

  /** The provider's own compaction turn: it runs and completes like any turn. */
  const compactsThread = (completes = true) => [
    Story.call(Provider.compactThread, { threadId: worker, text: "/compact" }),
    Story.succeed(Provider.compactThread),
    Story.emit(Provider.turnRunning(worker)),
    ...(completes ? [Story.emit(Provider.turnCompleted(worker))] : []),
  ];
  const resumeNotice = (projection: {
    readonly messages: ReadonlyArray<{
      readonly role: string;
      readonly notification?: { readonly source: { readonly kind: string } } | undefined;
    }>;
  }) => projection.messages.filter((message) => message.notification?.source.kind === "system");
  const userMessages = (projection: {
    readonly messages: ReadonlyArray<{ readonly role: string; readonly createdBy: string }>;
  }) =>
    projection.messages.filter(
      (message) => message.role === "user" && message.createdBy === "user",
    );

  it.effect("compacts when the turn ends, then resumes the unfinished work exactly once", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.projection(worker, () => {
        assert.deepStrictEqual(lastResult(), {
          type: "scheduled",
          action: "keep_working",
          duplicate: false,
          replaced: false,
        });
      }),
      // Nothing is sent while the turn is still running.
      Story.runs(worker, ["running"]),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(),
      // The follow-up reaches the provider as a turn of the compacted session.
      Story.turnStarts(worker, /^\[context-compaction\] .*Resume the unfinished task/),
      Story.runs(worker, ["completed", "completed", "running"]),
      Story.emit(Provider.turnCompleted(worker)),
      Story.runs(worker, ["completed", "completed", "completed"]),
      Story.projection(worker, (projection) => {
        const [notice] = resumeNotice(projection);
        assert.strictEqual(notice?.notification?.source.kind, "system");
        // The follow-up is a system notice from the agent side, never something the user typed.
        assert.lengthOf(userMessages(projection), 1);
        assert.lengthOf(projection.runs, 3);
      }),
      // Another settle pass sends nothing more.
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "completed", "completed"]),
    ),
  );

  it.effect("compacts and stops when asked to compact after this turn", () =>
    story(
      Story.runningTurn(worker, "finish the feature"),
      request("after_turn"),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "completed"]),
      Story.projection(worker, (projection) => {
        assert.lengthOf(resumeNotice(projection), 0);
        assert.lengthOf(projection.runs, 2);
      }),
    ),
  );

  it.effect("sends one compaction and one follow-up for a duplicate request", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      request("keep_working"),
      Story.projection(worker, () => {
        assert.deepStrictEqual(lastResult(), {
          type: "scheduled",
          action: "keep_working",
          duplicate: true,
          replaced: false,
        });
      }),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(),
      Story.turnStarts(worker, /Resume the unfinished task/),
      Story.emit(Provider.turnCompleted(worker)),
      Story.runs(worker, ["completed", "completed", "completed"]),
    ),
  );

  it.effect("lets a later request replace an earlier one", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      request("after_turn"),
      Story.projection(worker, () => {
        assert.deepStrictEqual(lastResult(), {
          type: "scheduled",
          action: "after_turn",
          duplicate: false,
          replaced: true,
        });
      }),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "completed"]),
    ),
  );

  it.effect("sends nothing after the request is cancelled", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.run(
        "cancel",
        Effect.suspend(() => compaction.cancel(worker)).pipe(
          Effect.tap((had) => Effect.sync(() => assert.isTrue(had))),
        ),
      ),
      Story.emit(Provider.turnCompleted(worker)),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed"]),
    ),
  );

  it.effect("drops the request when a person queued a message behind the turn", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.when(Thread.queue(worker, "actually, do this instead")),
      Story.emit(Provider.turnCompleted(worker)),
      // The person's message runs next; no compaction goes ahead of it or after it.
      Story.turnStarts(worker, "actually, do this instead"),
      Story.emit(Provider.turnCompleted(worker)),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "completed"]),
    ),
  );

  it.effect("drops the request when the turn is stopped", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.when(Thread.stop(worker)),
      Story.turnInterrupts(worker),
      Story.advance("1 hour"),
      Story.runs(worker, ["interrupted"]),
    ),
  );

  it.effect("drops the request when the turn fails", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("after_turn"),
      Story.emit(Provider.turnFailed(worker, { message: "the model failed" })),
      Story.advance("1 hour"),
      Story.runs(worker, ["failed"]),
    ),
  );

  it.effect("drops the request when the context was compacted while the turn ran", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.emit(
        Provider.turnItem(worker, {
          type: "compaction",
          id: "native-compaction",
          status: "completed",
          driver: null,
        }),
      ),
      Story.emit(Provider.turnCompleted(worker)),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed"]),
    ),
  );

  it.effect("does not resume when the compaction fails", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(false),
      Story.emit(Provider.turnFailed(worker, { message: "compaction failed" })),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "failed"]),
      Story.projection(worker, (projection) => {
        assert.lengthOf(resumeNotice(projection), 0);
      }),
    ),
  );

  it.effect("leaves a person's message sent during the compaction first, with no resume", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(false),
      Story.when(Thread.queue(worker, "new instruction")),
      Story.emit(Provider.turnCompleted(worker)),
      Story.turnStarts(worker, "new instruction"),
      Story.emit(Provider.turnCompleted(worker)),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "completed", "completed"]),
      Story.projection(worker, (projection) => {
        assert.lengthOf(resumeNotice(projection), 0);
      }),
    ),
  );

  it.effect("refuses a request when no turn is running", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      Story.emit(Provider.turnCompleted(worker)),
      request("keep_working"),
      Story.projection(worker, () => {
        assert.deepStrictEqual(lastResult(), { type: "refused", reason: "not-running" });
      }),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed"]),
    ),
  );

  it.effect("compacts and resumes a captain's own thread like any agent's", () => {
    const captainStory = Story.make({
      name: "agent-compaction-captain",
      settings: { captainModeEnabled: true },
      serverWorkers: [
        AgentCompaction.make.pipe(
          Effect.tap((service) =>
            Effect.sync(() => {
              compaction = service;
            }),
          ),
        ),
      ],
    });
    const captain = Thread.ref("captain");
    return captainStory(
      Story.runningTurn(captain, "ship the release"),
      Story.emit(Provider.turnCompleted(captain)),
      Story.when(Thread.captain(captain, true)),
      Story.call(Provider.unloadThread, { threadId: captain }),
      Story.succeed(Provider.unloadThread),
      Story.when(Thread.queue(captain, "take over the release")),
      Story.turnStarts(captain, /^take over the release\n/),
      Story.run(
        "t3_thread_compact keep_working",
        Effect.suspend(() =>
          compaction.request({ threadId: captain, action: "keep_working" }),
        ).pipe(
          Effect.tap((result) => Effect.sync(() => assert.strictEqual(result.type, "scheduled"))),
          Effect.orDie,
        ),
      ),
      Story.emit(Provider.turnCompleted(captain)),
      Story.call(Provider.compactThread, { threadId: captain, text: "/compact" }),
      Story.succeed(Provider.compactThread),
      Story.emit(Provider.turnRunning(captain)),
      Story.emit(Provider.turnCompleted(captain)),
      Story.turnStarts(captain, /Resume the unfinished task/),
      Story.emit(Provider.turnCompleted(captain)),
      Story.advance("1 hour"),
      Story.runs(captain, ["completed", "completed", "completed", "completed"]),
    );
  });

  it.effect.each(["claudeAgent", "antigravity"] as const)(
    "compacts and resumes a %s thread the same way",
    (driver) =>
      Story.make({
        name: `agent-compaction-${driver}`,
        providers: { [driver]: { driver } },
        serverWorkers: [
          AgentCompaction.make.pipe(
            Effect.tap((service) =>
              Effect.sync(() => {
                compaction = service;
              }),
            ),
          ),
        ],
      })(
        Story.runningTurn(worker, "build the feature"),
        request("keep_working"),
        Story.emit(Provider.turnCompleted(worker)),
        compactsThread(),
        Story.turnStarts(worker, /Resume the unfinished task/),
        Story.emit(Provider.turnCompleted(worker)),
        Story.runs(worker, ["completed", "completed", "completed"]),
      ),
  );

  it.effect("refuses a provider that has no native compaction", () =>
    Story.make({
      name: "agent-compaction-unsupported",
      providers: { opencode: { driver: "opencode" } },
      serverWorkers: [
        AgentCompaction.make.pipe(
          Effect.tap((service) =>
            Effect.sync(() => {
              compaction = service;
            }),
          ),
        ),
      ],
    })(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.projection(worker, () => {
        assert.deepStrictEqual(lastResult(), { type: "refused", reason: "unsupported-provider" });
      }),
      Story.emit(Provider.turnCompleted(worker)),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed"]),
    ),
  );

  it.effect("refuses a second keep-working request from the turn a compaction restarted", () =>
    story(
      Story.runningTurn(worker, "build the feature"),
      request("keep_working"),
      Story.emit(Provider.turnCompleted(worker)),
      compactsThread(),
      Story.turnStarts(worker, /Resume the unfinished task/),
      request("keep_working"),
      Story.projection(worker, () => {
        assert.deepStrictEqual(lastResult(), { type: "refused", reason: "resumed-by-compaction" });
      }),
      Story.emit(Provider.turnCompleted(worker)),
      Story.advance("1 hour"),
      Story.runs(worker, ["completed", "completed", "completed"]),
    ),
  );
});
