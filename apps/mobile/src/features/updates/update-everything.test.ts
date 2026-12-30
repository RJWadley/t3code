import { describe, expect, it, vi } from "vite-plus/test";

import {
  appStageNeedsAttention,
  type UpdateEverythingStage,
  type UpdateEverythingSteps,
  updateEverything,
  waitUntil,
} from "./update-everything";

function makeSteps(overrides: Partial<UpdateEverythingSteps> = {}) {
  const calls: string[] = [];
  const stages: UpdateEverythingStage[] = [];
  const steps: UpdateEverythingSteps = {
    onStage: (stage) => stages.push(stage),
    servers: vi.fn(async () => {
      calls.push("servers");
      return { updated: 1, issues: [] };
    }),
    afterServers: vi.fn(async () => {
      calls.push("afterServers");
    }),
    providers: vi.fn(async () => {
      calls.push("providers");
      return { summary: "Provider updated", failure: null };
    }),
    confirmAppDespiteProblems: vi.fn(async () => {
      calls.push("confirm");
      return true;
    }),
    app: vi.fn(async () => {
      calls.push("app");
      return { status: "prompted" as const };
    }),
    errorText: (error) => (error instanceof Error ? error.message : "failed"),
    ...overrides,
  };
  return { steps, calls, stages };
}

describe("updateEverything", () => {
  it("updates servers, then providers, then the app last", async () => {
    const { steps, calls, stages } = makeSteps();

    const run = await updateEverything(steps);

    expect(calls).toEqual(["servers", "afterServers", "providers", "app"]);
    expect(stages).toEqual(["servers", "providers", "app"]);
    expect(run?.app).toEqual({ status: "prompted" });
    expect(steps.confirmAppDespiteProblems).not.toHaveBeenCalled();
  });

  it("stops before anything else when the server confirmation is declined", async () => {
    const { steps, calls } = makeSteps({ servers: vi.fn(async () => null) });

    expect(await updateEverything(steps)).toBeNull();
    expect(calls).toEqual([]);
    expect(steps.providers).not.toHaveBeenCalled();
    expect(steps.app).not.toHaveBeenCalled();
  });

  it("does not wait for servers when none were updated", async () => {
    const { steps } = makeSteps({ servers: vi.fn(async () => ({ updated: 0, issues: [] })) });

    await updateEverything(steps);

    expect(steps.afterServers).not.toHaveBeenCalled();
    expect(steps.app).toHaveBeenCalledOnce();
  });

  it("asks before the app update when a server was not updated, and keeps the problems if declined", async () => {
    const issues = [{ label: "Mac mini", reason: "needs a manual update" }];
    const { steps } = makeSteps({
      servers: vi.fn(async () => ({ updated: 0, issues })),
      confirmAppDespiteProblems: vi.fn(async () => false),
    });

    const run = await updateEverything(steps);

    expect(steps.providers).toHaveBeenCalledOnce();
    expect(steps.app).not.toHaveBeenCalled();
    expect(run?.servers.issues).toEqual(issues);
    expect(run?.app).toEqual({ status: "skipped" });
  });

  it("updates the app after problems once the user agrees", async () => {
    const { steps } = makeSteps({
      providers: vi.fn(async () => ({
        summary: null,
        failure: { title: "Provider update failed", reason: "Codex: offline" },
      })),
    });

    const run = await updateEverything(steps);

    expect(steps.confirmAppDespiteProblems).toHaveBeenCalledOnce();
    expect(run?.providers.failure?.reason).toBe("Codex: offline");
    expect(run?.app).toEqual({ status: "prompted" });
  });

  it("reports an app step that throws, without losing the earlier results", async () => {
    const { steps } = makeSteps({
      app: vi.fn(async () => {
        throw new Error("download failed");
      }),
    });

    const run = await updateEverything(steps);

    expect(run?.servers.updated).toBe(1);
    expect(run?.app).toEqual({ status: "failed", reason: "download failed" });
  });
});

describe("an app step that found no update server", () => {
  it("is not a problem: servers and providers still finish and nothing is asked", async () => {
    const { steps, calls } = makeSteps({
      app: vi.fn(async () => ({ status: "offline" as const })),
    });

    const run = await updateEverything(steps);

    expect(calls).toEqual(["servers", "afterServers", "providers"]);
    expect(run?.servers.updated).toBe(1);
    expect(run?.providers.summary).toBe("Provider updated");
    expect(run?.app).toEqual({ status: "offline" });
    expect(appStageNeedsAttention(run!.app)).toBe(false);
    expect(steps.confirmAppDespiteProblems).not.toHaveBeenCalled();
  });

  it("is retried by the next run, which updates the app once a server is back", async () => {
    let connected = false;
    const app = vi.fn(async () => ({
      status: connected ? ("prompted" as const) : ("offline" as const),
    }));
    const { steps } = makeSteps({ app });

    expect((await updateEverything(steps))?.app.status).toBe("offline");
    connected = true;
    expect((await updateEverything(steps))?.app.status).toBe("prompted");
    expect(app).toHaveBeenCalledTimes(2);
  });
});

describe("appStageNeedsAttention", () => {
  it.each([
    ["prompted", false],
    ["current", false],
    ["skipped", false],
    ["offline", false],
    ["unavailable", true],
    ["permission", true],
    ["missing", true],
    ["mismatch", true],
    ["failed", true],
  ] as const)("%s -> %s", (status, expected) => {
    const app =
      status === "failed"
        ? { status, reason: "x" }
        : ({ status } as Parameters<typeof appStageNeedsAttention>[0]);
    expect(appStageNeedsAttention(app)).toBe(expected);
  });
});

describe("waitUntil", () => {
  it("resolves true as soon as the condition holds", async () => {
    let checks = 0;
    const sleep = vi.fn(async () => {});

    const ready = await waitUntil(() => ++checks === 3, { timeoutMs: 10_000, sleep });

    expect(ready).toBe(true);
    expect(sleep).toHaveBeenCalledTimes(2);
  });

  it("gives up once the timeout has passed", async () => {
    const sleep = vi.fn(async () => {});

    const ready = await waitUntil(() => false, { timeoutMs: 3_000, intervalMs: 1_000, sleep });

    expect(ready).toBe(false);
    expect(sleep).toHaveBeenCalledTimes(3);
  });
});
