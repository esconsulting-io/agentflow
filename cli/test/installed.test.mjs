import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { once } from "node:events";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";

const run = promisify(execFile);
const binary =
  process.env.AGENTFLOW_TEST_CLI ??
  fileURLToPath(new URL("../dist/cli.js", import.meta.url));

test("installed CLI logs in, lists agents, streams a turn and removes its profile", async (t) => {
  const home = await mkdtemp(path.join(tmpdir(), "agentflow-cli-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const cli = (...args) =>
    run(process.execPath, [binary, ...args], {
      env: {
        HOME: home,
        USERPROFILE: home,
        PATH: process.env.PATH,
        NO_COLOR: "1",
      },
      timeout: 15000,
    });
  const requests = [];
  let keepStreamOpen = false;
  let disconnected;
  const server = createServer(async (req, res) => {
    requests.push([req.method, req.url]);
    if (req.url === "/api/v1/agents") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify([{ id: "agent-1", name: "fixture-agent" }]));
    } else if (req.url === "/api/v1/conversations" && req.method === "POST") {
      res.setHeader("Content-Type", "application/json");
      res.end(
        JSON.stringify({
          conversation: { id: "thread-1", agent_id: "agent-1" },
        })
      );
    } else if (
      req.url === "/api/v1/agents/agent-1/chat" &&
      req.method === "POST"
    ) {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const turn = JSON.parse(Buffer.concat(chunks));
      if (
        req.headers.accept !== "text/event-stream" ||
        !turn.stream ||
        !turn.message_id ||
        turn.conversation_id !== "thread-1" ||
        turn.message !== "hello"
      ) {
        res.writeHead(422).end();
        return;
      }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      if (keepStreamOpen) {
        res.on("close", () => disconnected());
        res.write(
          'data: {"type":"delta","call_id":"root","content":"ready","metadata":{}}\n\n'
        );
        return;
      }
      res.write('data: {"type":"delta","call_id":"root","content":"stream');
      setImmediate(() =>
        res.end(
          'ed","metadata":{}}\n\ndata: {"type":"end","call_id":"root","content":{"result":"streamed"},"metadata":{}}\n\n'
        )
      );
    } else {
      res.writeHead(404);
      res.end();
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const endpoint = `http://127.0.0.1:${server.address().port}`;
  assert.match((await cli("--help")).stdout, /approvals/);
  assert.match(
    (await cli("login", "-m", "dev", "-e", endpoint)).stdout,
    /Saved profile 'default'/
  );
  const credentials = path.join(home, ".agentflow/credentials.toml");
  assert.ok((await readFile(credentials, "utf8")).includes(endpoint));
  assert.ok((await cli("whoami")).stdout.includes(endpoint));
  assert.match((await cli("agents", "list")).stdout, /fixture-agent/);
  assert.equal(
    (await cli("agents", "run", "fixture-agent", "hello")).stdout,
    "streamed\n"
  );
  assert.deepEqual(requests.slice(-2), [
    ["POST", "/api/v1/conversations"],
    ["POST", "/api/v1/agents/agent-1/chat"],
  ]);
  assert.equal(
    (await cli("agents", "run", "--no-stream", "fixture-agent", "hello"))
      .stdout,
    "streamed\n"
  );
  await assert.rejects(
    cli("agents", "run", "missing-agent", "hello"),
    (error) =>
      error.code === 1 &&
      error.stdout === "" &&
      error.stderr.includes("missing-agent")
  );
  if (process.platform !== "win32") {
    keepStreamOpen = true;
    const closed = new Promise((resolve) => {
      disconnected = resolve;
    });
    const child = spawn(
      process.execPath,
      [binary, "agents", "run", "fixture-agent", "hello"],
      {
        env: { HOME: home, PATH: process.env.PATH },
        timeout: 10000,
      }
    );
    const exited = once(child, "exit");
    const [chunk] = await once(child.stdout, "data", {
      signal: AbortSignal.timeout(8000),
    });
    assert.equal(chunk.toString(), "ready");
    child.kill("SIGINT");
    assert.deepEqual(await exited, [null, "SIGINT"]);
    await closed;
  }
  await cli("logout", "--yes");
  assert.ok(!(await readFile(credentials, "utf8")).includes(endpoint));
});

test("the next CLI process reuses refreshed credentials and profile output masks them", async (t) => {
  const { mkdir, writeFile } = await import("node:fs/promises");
  const home = await mkdtemp(path.join(tmpdir(), "agentflow-profile-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const attempts = [];
  const grants = [];
  const server = createServer(async (req, res) => {
    if (req.url === "/oauth/token") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      grants.push(JSON.parse(Buffer.concat(chunks)));
      res
        .writeHead(200, { "Content-Type": "application/json" })
        .end(
          JSON.stringify({ access_token: "renewed", refresh_token: "rotated" })
        );
      return;
    }
    attempts.push(req.headers.authorization);
    if (req.headers.authorization !== "Bearer renewed")
      res.writeHead(401).end();
    else res.writeHead(200, { "Content-Type": "application/json" }).end("[]");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const endpoint = `http://127.0.0.1:${server.address().port}`;
  // Redirect only the fixture issuer's HTTPS URL to the local token endpoint.
  const preload =
    "const send = globalThis.fetch; globalThis.fetch = (input, init) => send(" +
    "input === 'https://issuer.test/oauth/token' ? process.env.TEST_ISSUER + '/oauth/token' : input, init)";
  const cli = (...args) =>
    run(
      process.execPath,
      [
        "--import",
        "data:text/javascript," + encodeURIComponent(preload),
        binary,
        ...args,
      ],
      {
        env: {
          HOME: home,
          USERPROFILE: home,
          PATH: process.env.PATH,
          TEST_ISSUER: endpoint,
          NO_COLOR: "1",
        },
        timeout: 15000,
      }
    );
  await mkdir(path.join(home, ".agentflow"));
  const pathName = path.join(home, ".agentflow/credentials.toml");
  await writeFile(
    pathName,
    [
      "[profiles.existing]",
      'access_token = "expired"',
      'refresh_token = "initial"',
      'auth0_domain = "issuer.test"',
      'client_id = "cli"',
      `endpoint = "${endpoint}"`,
    ].join("\n"),
    { mode: 0o600 }
  );
  await cli("agents", "list", "--profile", "existing");
  await cli("agents", "list", "--profile", "existing");
  assert.deepEqual(attempts, [
    "Bearer expired",
    "Bearer renewed",
    "Bearer renewed",
  ]);
  assert.deepEqual(grants, [
    { grant_type: "refresh_token", client_id: "cli", refresh_token: "initial" },
  ]);
  assert.match(await readFile(pathName, "utf8"), /rotated/);
  const { stdout } = await cli("profiles", "show", "existing");
  assert.ok(stdout.includes("***") && !/renewed|rotated/.test(stdout));
});
