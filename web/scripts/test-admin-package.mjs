import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const archive = process.argv[2];
if (!archive) throw new Error("Pass the path to the packed Admin tarball.");
const consumer = mkdtempSync(join(tmpdir(), "agentflow-admin-consumer-"));
try {
  writeFileSync(join(consumer, "package.json"), '{"private":true,"type":"module"}');
  execFileSync("npm", ["install", "--offline", "--cache", join(consumer, ".npm-cache"), "--ignore-scripts", "--no-audit", "--no-fund", resolve(archive)], {
    cwd: consumer, stdio: "inherit",
  });
  const installed = join(consumer, "node_modules/@es-agentflow/admin");
  const manifest = JSON.parse(readFileSync(join(installed, "package.json"), "utf8"));
  const web = JSON.parse(readFileSync("package.json", "utf8"));
  assert.equal(manifest.agentflow.sdk, web.dependencies["@es-agentflow/sdk"]);
  assert.equal(manifest.agentflow.acorn, web.dependencies["@es-agentflow/acorn-ui-agentflow"]);
  assert.equal(manifest.agentflow.revision, execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8" }).trim());
  assert.equal(manifest.dependencies, undefined);
  const bin = join(consumer, "node_modules/.bin/agentflow-admin");
  assert.match(readFileSync(bin, "utf8"), /^#!\/usr\/bin\/env node/);
  execFileSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import { once } from "node:events";
    import { createServer } from "node:http";
    import { spawn } from "node:child_process";
    import { createAdminServer } from "@es-agentflow/admin";
    const upstream = createServer((request, response) => {
      response.end(JSON.stringify({ path: request.url, authorization: request.headers.authorization }));
    });
    upstream.listen(0, "127.0.0.1");
    await once(upstream, "listening");
    const server = createAdminServer({
      APP_PREVIEW_MODE: "false",
      AUTH_PROVIDER: "oidc",
      OIDC_ISSUER: "https://login.example.com",
      OIDC_CLIENT_ID: "fixture",
      OIDC_PROVIDER: "fixture",
      AGENTFLOW_ALLOW_INSECURE_UPSTREAM: "true",
      AGENTFLOW_API_URL: "http://127.0.0.1:" + upstream.address().port,
    });
    assert.equal(server.listening, false);
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    const origin = "http://127.0.0.1:" + server.address().port;
    try {
      assert.equal(await (await fetch(origin + "/healthz")).text(), "ok");
      const config = await (await fetch(origin + "/api/runtime-config")).json();
      assert.equal(config.mode, "live");
      const html = await (await fetch(origin + "/configuration/agents")).text();
      assert.match(html, /<div id="app">/);
      const asset = html.match(/<script[^>]*src="([^"]+)"/)[1];
      const script = await fetch(new URL(asset, origin));
      assert.equal(script.status, 200);
      assert.match(script.headers.get("content-type"), /javascript/);
      await script.arrayBuffer();
      const url = origin + "/api/agentflow/api/v1/agents";
      assert.equal((await fetch(url)).status, 401);
      const response = await fetch(url, { headers: { Authorization: "Bearer fixture" } });
      assert.deepEqual(await response.json(), { path: "/api/v1/agents", authorization: "Bearer fixture" });
    } finally {
      server.close();
      upstream.close();
    }
    const cli = spawn(process.execPath, ["node_modules/.bin/agentflow-admin"], {
      env: { PORT: "0", APP_PREVIEW_MODE: "true" }, stdio: ["ignore", "pipe", "inherit"],
    });
    try {
      const [output] = await once(cli.stdout, "data", { signal: AbortSignal.timeout(10_000) });
      assert.match(output.toString(), /listening on 127[.]0[.]0[.]1:/);
    } finally {
      cli.kill("SIGTERM");
    }
  `], { cwd: consumer, stdio: "inherit", timeout: 30_000 });
  console.log("Installed Admin package passed the Node server smoke test.");
} finally {
  rmSync(consumer, { recursive: true, force: true });
}
