import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { approvedCallback, approvedSignIn, publicSettingNames } from "../tests/e2e/prerequisites.ts";

const args = process.argv.slice(2);
const list = args.length === 1 && args[0] === "--list";
const check = args.includes("--check");
const callback = args.includes("--callback");
if (new Set(args).size !== args.length || (!list && args.some((arg) => arg !== "--check" && arg !== "--callback"))) {
  console.error("Use test:e2e [--callback] [--check] or test:e2e --list; diagnostic/artifact overrides are not supported.");
  process.exit(2);
}
const behavior = callback ? "e2e/auth.callback.success" : "e2e/auth.signin.start";

if (!list) {
  try { (callback ? approvedCallback : approvedSignIn)(process.env); }
  catch (error) {
    console.error(error instanceof Error ? error.message : "Connected sign-in prerequisites unavailable.");
    process.exit(2);
  }
}
if (check) {
  console.log("Prerequisite syntax valid; deployment settings and reachability remain unverified. No network contacted.");
  process.exit(0);
}

const env: Record<string, string> = { PLAYWRIGHT_NO_COPY_PROMPT: "1" };
for (const name of ["PATH", "HOME", "TMPDIR", "SystemRoot"]) {
  if (process.env[name] !== undefined) env[name] = process.env[name]!;
}
if (!list) for (const name of [...publicSettingNames, "AGENTFLOW_E2E_ALLOW_AUTH0", "AGENTFLOW_E2E_ENVIRONMENT", ...(callback ? ["AGENTFLOW_E2E_ALLOW_CALLBACK"] : [])]) {
  env[name] = process.env[name]!;
}
env.AGENTFLOW_E2E_BEHAVIOR = behavior;
const root = fileURLToPath(new URL("..", import.meta.url));
const cli = fileURLToPath(new URL("../node_modules/@playwright/test/cli.js", import.meta.url));
const result = spawnSync(process.execPath, [cli, "test", "--config", "playwright.config.ts", ...(list ? ["--list", "--reporter=list"] : ["--grep", `${behavior.replaceAll(".", "\\.")}$`])], {
  cwd: root, env, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], maxBuffer: 1024 * 1024,
});
if (list) {
  if (result.status === 0 && /Total: 2 tests in 2 files/.test(result.stdout) &&
    ["e2e/auth.signin.start", "e2e/auth.callback.success"].every((id) => result.stdout.includes(id))) {
    console.log("Discovered 2 mapped tests: e2e/auth.signin.start, e2e/auth.callback.success. Not executed.");
    process.exit(0);
  }
} else {
  for (const line of result.stdout?.split(/\r?\n/) ?? []) {
    if (/^(PASS|FAIL) e2e\/auth\.(signin\.start|callback\.success) (hosted-login-only|callback-only|runtime|entry|authorize|hosted-login|callback|runner)$/.test(line) ||
      line === "UNVERIFIED connected-auth runner-prerequisites") console.log(line);
  }
  if (result.status === 0 && result.stdout.includes(`PASS ${behavior} ${callback ? "callback-only" : "hosted-login-only"}`)) process.exit(0);
}
console.error("Connected sign-in did not pass. Raw diagnostics suppressed to protect transaction material.");
process.exit(1);
