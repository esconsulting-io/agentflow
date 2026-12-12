// Use a dedicated QA tenant. The streaming probe creates a conversation there.
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const { SDK_TEST_ENDPOINT, SDK_TEST_TOKEN, SDK_TEST_AGENT, SDK_TEST_REPLY } = process.env;
for (const [name, value] of Object.entries({ SDK_TEST_ENDPOINT, SDK_TEST_TOKEN, SDK_TEST_AGENT, SDK_TEST_REPLY })) {
  if (!value) throw new Error(`Configure ${name} for the compatibility deployment`);
}
const url = new URL(SDK_TEST_ENDPOINT);
assert.equal(url.protocol, "https:", "The deployment must use HTTPS");
const home = await mkdtemp(path.join(tmpdir(), "agentflow-deployment-"));
const binary = path.resolve("node_modules/@es-agentflow/cli/dist/cli.js");
const exec = promisify(execFile);
const run = (...args) => exec(process.execPath, [binary, ...args], {
  env: { PATH: process.env.PATH, HOME: home, USERPROFILE: home, NO_COLOR: "1" },
  timeout: 60000,
});
try {
  await mkdir(path.join(home, ".agentflow"), { mode: 0o700 });
  await writeFile(path.join(home, ".agentflow/credentials.toml"),
    `[profiles.default]\nstrategy = "user"\nendpoint = ${JSON.stringify(url.href)}\naccess_token = ${JSON.stringify(SDK_TEST_TOKEN)}\n`,
    { mode: 0o600 });
  const { stdout: agents } = await run("agents", "list");
  assert.ok(agents.includes(SDK_TEST_AGENT), "The fixture agent must be visible to the test user");
  const { stdout } = await run("agents", "run", SDK_TEST_AGENT, "Reply with the configured compatibility test response.");
  assert.ok(stdout.includes(SDK_TEST_REPLY), "The streamed response must contain the configured fixture reply");
} finally {
  await rm(home, { recursive: true, force: true });
}
