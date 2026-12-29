// oxlint-disable effecttsgo/node-builtin-import -- Runs the real swap helpers against temp folders.
import * as NodeChildProcess from "node:child_process";
import * as NodeFS from "node:fs";
import * as NodeOS from "node:os";
import * as NodePath from "node:path";
import * as HostProcess from "@t3tools/shared/HostProcess";
import { afterEach, beforeEach, describe, expect, it } from "vite-plus/test";

import {
  MAC_SWAP_SCRIPT,
  PERSONAL_INSTALL_ENV as ENV,
  WINDOWS_SWAP_SCRIPT,
} from "./personalInstallScripts.ts";

let root: string;
beforeEach(() => {
  root = NodeFS.mkdtempSync(NodePath.join(NodeOS.tmpdir(), "personal-swap-"));
});
afterEach(() => {
  NodeFS.rmSync(root, { recursive: true, force: true });
});

function exitedPid(): number {
  const child = NodeChildProcess.spawnSync(process.execPath, ["-e", "0"]);
  return child.pid;
}

const read = (file: string) => NodeFS.readFileSync(file, "utf8");

describe.skipIf(HostProcess.Platform.defaultValue() === "win32")("macOS swap helper", () => {
  function setup() {
    const bin = NodePath.join(root, "bin");
    NodeFS.mkdirSync(bin);
    // `open` launches the app; record what it was asked to open instead.
    NodeFS.writeFileSync(NodePath.join(bin, "open"), `#!/bin/sh\necho "$1" >> "${root}/opened"\n`, {
      mode: 0o755,
    });
    const install = NodePath.join(root, "Applications", "T3 Personal.app");
    const hold = NodePath.join(root, "Applications", ".T3 Personal.app.update");
    const staged = NodePath.join(hold, "T3 Code (Beta).app");
    NodeFS.mkdirSync(install, { recursive: true });
    NodeFS.writeFileSync(NodePath.join(install, "version"), "old");
    return { bin, install, hold, staged, log: NodePath.join(root, "update.log") };
  }

  const run = (paths: ReturnType<typeof setup>, pid: number) =>
    NodeChildProcess.spawnSync("/bin/sh", ["-c", MAC_SWAP_SCRIPT], {
      env: {
        PATH: `${paths.bin}:${process.env.PATH}`,
        [ENV.pid]: String(pid),
        [ENV.install]: paths.install,
        [ENV.staged]: paths.staged,
        [ENV.hold]: paths.hold,
        [ENV.log]: paths.log,
      },
      encoding: "utf8",
    });

  it("moves the staged app into place, keeps the previous one and opens the result", () => {
    const paths = setup();
    NodeFS.mkdirSync(paths.staged, { recursive: true });
    NodeFS.writeFileSync(NodePath.join(paths.staged, "version"), "new");
    expect(run(paths, exitedPid()).status).toBe(0);
    expect(read(NodePath.join(paths.install, "version"))).toBe("new");
    expect(read(NodePath.join(paths.hold, "previous.app", "version"))).toBe("old");
    expect(read(paths.log)).toContain("updated");
    expect(read(NodePath.join(root, "opened")).trim()).toBe(paths.install);
  });

  it("leaves the install alone when the staged update is gone", () => {
    const paths = setup();
    expect(run(paths, exitedPid()).status).toBe(1);
    expect(read(NodePath.join(paths.install, "version"))).toBe("old");
    expect(read(paths.log)).toContain("staged update is missing");
  });

  it("waits for the app to exit before touching the install", async () => {
    const paths = setup();
    NodeFS.mkdirSync(paths.staged, { recursive: true });
    const app = NodeChildProcess.spawn(process.execPath, ["-e", "setTimeout(() => {}, 1500)"]);
    const result = await new Promise<NodeChildProcess.SpawnSyncReturns<string>>((resolve) => {
      const helper = NodeChildProcess.spawn("/bin/sh", ["-c", MAC_SWAP_SCRIPT], {
        env: {
          PATH: `${paths.bin}:${process.env.PATH}`,
          [ENV.pid]: String(app.pid),
          [ENV.install]: paths.install,
          [ENV.staged]: paths.staged,
          [ENV.hold]: paths.hold,
          [ENV.log]: paths.log,
        },
      });
      helper.on("close", (status) =>
        resolve({ status } as NodeChildProcess.SpawnSyncReturns<string>),
      );
    });
    expect(result.status).toBe(0);
    // The helper only finished after the app it was waiting for had exited.
    expect(app.exitCode ?? app.signalCode).not.toBeNull();
    expect(NodeFS.existsSync(NodePath.join(paths.install, "version"))).toBe(false);
  });
});

describe.skipIf(HostProcess.Platform.defaultValue() !== "win32")("Windows swap helper", () => {
  it("swaps the staged folder in, keeps the previous install and starts the app", () => {
    const install = NodePath.join(root, "Programs", "T3-Personal-0.2.0");
    const staged = `${install}.update`;
    NodeFS.mkdirSync(install, { recursive: true });
    NodeFS.writeFileSync(NodePath.join(install, "version"), "old");
    NodeFS.mkdirSync(staged, { recursive: true });
    NodeFS.writeFileSync(NodePath.join(staged, "version"), "new");
    // whoami.exe stands in for the app executable, so the relaunch has something to start.
    NodeFS.copyFileSync(
      NodePath.join(process.env.SystemRoot ?? "C:\\Windows", "System32", "whoami.exe"),
      NodePath.join(staged, "app.exe"),
    );
    const log = NodePath.join(root, "update.log");
    const result = NodeChildProcess.spawnSync(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-Command", WINDOWS_SWAP_SCRIPT],
      {
        env: {
          ...process.env,
          [ENV.pid]: String(exitedPid()),
          [ENV.install]: install,
          [ENV.staged]: staged,
          [ENV.hold]: staged,
          [ENV.exe]: "app.exe",
          [ENV.log]: log,
        },
        encoding: "utf8",
      },
    );
    expect(result.status).toBe(0);
    expect(read(NodePath.join(install, "version"))).toBe("new");
    expect(read(NodePath.join(`${install}.previous`, "version"))).toBe("old");
    expect(read(log)).toContain("updated");
  });
});
