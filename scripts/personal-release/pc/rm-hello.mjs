// Starts a resource-monitor binary and checks its `hello` line, as verify_windows does.
//   node rm-hello.mjs <binary> <expected-arch>
import * as NodeChildProcess from "node:child_process";

const [binary, expectedArch] = process.argv.slice(2);
const monitor = NodeChildProcess.spawn(binary, { stdio: ["pipe", "pipe", "inherit"] });
monitor.stdout.setEncoding("utf8");
let output = "";
const exited = new Promise((resolve) => monitor.on("close", resolve));
const timer = setTimeout(() => {
  console.error(`Resource monitor ${binary} did not say hello within 20s.`);
  monitor.kill();
  process.exit(1);
}, 20_000);
const hello = await new Promise((resolve, reject) => {
  monitor.on("error", reject);
  monitor.on("close", () => reject(new Error(`Resource monitor exited before hello: ${output}`)));
  monitor.stdout.on("data", (chunk) => {
    output += chunk;
    const end = output.indexOf("\n");
    if (end !== -1) resolve(JSON.parse(output.slice(0, end)));
  });
});
clearTimeout(timer);
if (hello.type !== "hello" || hello.arch !== expectedArch) {
  throw new Error(`Unexpected hello from ${binary}: ${JSON.stringify(hello)}`);
}
monitor.stdin.end();
monitor.kill();
await exited;
console.log(`resource monitor ok: ${binary} (${hello.arch})`);
