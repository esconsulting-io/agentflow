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
      assert.equal(
        req.headers["content-type"],
        "application/x-www-form-urlencoded"
      );
      grants.push(
        Object.fromEntries(
          new URLSearchParams(Buffer.concat(chunks).toString())
        )
      );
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
  const legacy = await cli("agents", "list", "--profile", "existing");
  assert.match(legacy.stderr, /`auth0_domain` is deprecated/);
  assert.match(
    legacy.stderr,
    /token_url = "https:\/\/issuer\.test\/oauth\/token"/
  );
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

async function isolatedCli(t, extraEnv = {}) {
  const { mkdir, writeFile, chmod } = await import("node:fs/promises");
  const home = await mkdtemp(path.join(tmpdir(), "agentflow-oidc-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  // Stub the browser openers so device login never launches a real browser.
  const bin = path.join(home, "bin");
  await mkdir(bin);
  for (const name of ["xdg-open", "open"]) {
    await writeFile(path.join(bin, name), "#!/bin/sh\nexit 0\n");
    await chmod(path.join(bin, name), 0o755);
  }
  const cli = (...args) =>
    run(process.execPath, [binary, ...args], {
      env: {
        HOME: home,
        USERPROFILE: home,
        PATH: bin,
        NO_COLOR: "1",
        ...extraEnv,
      },
      timeout: 15000,
    });
  return {
    home,
    cli,
    credentials: path.join(home, ".agentflow/credentials.toml"),
    writeFile,
    mkdir,
  };
}

async function listen(t, handler) {
  const server = createServer(handler);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  return `http://127.0.0.1:${server.address().port}`;
}

async function readForm(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return Object.fromEntries(
    new URLSearchParams(Buffer.concat(chunks).toString())
  );
}

test(
  "device login discovers the provider from --issuer and saves a provider-neutral profile",
  { skip: process.platform === "win32" },
  async (t) => {
    const forms = [];
    const apiAuth = [];
    let issuer;
    issuer = await listen(t, async (req, res) => {
      const json = (body) =>
        res
          .writeHead(200, { "Content-Type": "application/json" })
          .end(JSON.stringify(body));
      if (req.url === "/.well-known/openid-configuration") {
        json({
          issuer: `${issuer}/`,
          token_endpoint: `${issuer}/protocol/token`,
          device_authorization_endpoint: `${issuer}/protocol/device`,
        });
      } else if (req.url === "/protocol/device") {
        forms.push(["device", await readForm(req)]);
        json({
          device_code: "dev-code",
          user_code: "ABCD-1234",
          verification_uri: `${issuer}/activate`,
          interval: 0,
          expires_in: 30,
        });
      } else if (req.url === "/protocol/token") {
        forms.push(["token", await readForm(req)]);
        json({ access_token: "user-token", refresh_token: "user-refresh" });
      } else if (req.url === "/api/v1/agents") {
        apiAuth.push(req.headers.authorization);
        json([]);
      } else res.writeHead(404).end();
    });
    const { cli, credentials } = await isolatedCli(t);

    const login = await cli(
      "login",
      "-e",
      issuer,
      "--issuer",
      `${issuer}/`,
      "--client-id",
      "cli"
    );

    assert.match(login.stdout, /User code: ABCD-1234/);
    assert.doesNotMatch(login.stdout + login.stderr, /auth0/i);
    assert.deepEqual(forms, [
      [
        "device",
        { client_id: "cli", scope: "openid profile email offline_access" },
      ],
      [
        "token",
        {
          grant_type: "urn:ietf:params:oauth:grant-type:device_code",
          device_code: "dev-code",
          client_id: "cli",
        },
      ],
    ]);
    const saved = await readFile(credentials, "utf8");
    assert.match(saved, new RegExp(`issuer = "${issuer}/"`));
    assert.doesNotMatch(saved, /auth0|audience|token_url/);
    const whoami = await cli("whoami");
    assert.match(whoami.stdout, /strategy: user/);
    assert.match(whoami.stdout, new RegExp(`token endpoint: ${issuer}/`));
    await cli("agents", "list");
    assert.deepEqual(apiAuth, ["Bearer user-token"]);
  }
);

test("device login without an identity provider explains the generic options", async (t) => {
  const { cli } = await isolatedCli(t);

  await assert.rejects(
    cli("login", "-e", "http://127.0.0.1:9", "--client-id", "cli"),
    (error) =>
      error.code === 1 &&
      error.stderr.includes("pass --issuer <url> (OpenID Connect discovery)") &&
      !/auth0/i.test(error.stderr)
  );
});

test("m2m profiles mint form-encoded grants at token_url and send only x-agentflow headers", async (t) => {
  const grants = [];
  const apiHeaders = [];
  const endpoint = await listen(t, async (req, res) => {
    if (req.url === "/realms/acme/token") {
      assert.equal(
        req.headers["content-type"],
        "application/x-www-form-urlencoded"
      );
      grants.push(await readForm(req));
      res
        .writeHead(200, { "Content-Type": "application/json" })
        .end(
          JSON.stringify({ access_token: "machine-token", expires_in: 3600 })
        );
      return;
    }
    apiHeaders.push(req.headers);
    res.writeHead(200, { "Content-Type": "application/json" }).end("[]");
  });
  const { cli, credentials, mkdir, writeFile, home } = await isolatedCli(t);
  await mkdir(path.join(home, ".agentflow"));
  await writeFile(
    credentials,
    [
      "[profiles.machine]",
      `endpoint = "${endpoint}"`,
      'strategy = "m2m"',
      'client_id = "worker"',
      'client_secret = "worker-secret"',
      'tenant = "acme"',
      'on_behalf_of = "svc-agent"',
      `token_url = "${endpoint}/realms/acme/token"`,
    ].join("\n"),
    { mode: 0o600 }
  );

  const result = await cli("agents", "list", "--profile", "machine");

  assert.equal(result.stderr, "");
  assert.deepEqual(grants, [
    {
      grant_type: "client_credentials",
      client_id: "worker",
      client_secret: "worker-secret",
    },
  ]);
  assert.equal(apiHeaders.length, 1);
  assert.equal(apiHeaders[0].authorization, "Bearer machine-token");
  assert.equal(apiHeaders[0]["x-agentflow-tenant"], "acme");
  assert.equal(apiHeaders[0]["x-agentflow-user-id"], "svc-agent");
  assert.deepEqual(
    Object.keys(apiHeaders[0]).filter((name) => name.startsWith("snc-")),
    []
  );
});

test("bearer login reads a static token from the named environment variable", async (t) => {
  const apiAuth = [];
  const endpoint = await listen(t, (req, res) => {
    apiAuth.push(req.headers.authorization);
    res.writeHead(200, { "Content-Type": "application/json" }).end("[]");
  });
  const { cli, credentials } = await isolatedCli(t, {
    AGENTFLOW_TEST_TOKEN: "local-hs256",
  });

  await cli(
    "login",
    "-m",
    "bearer",
    "-e",
    endpoint,
    "--token-env",
    "AGENTFLOW_TEST_TOKEN"
  );
  await cli("agents", "list");

  assert.match(
    await readFile(credentials, "utf8"),
    /access_token_env = "AGENTFLOW_TEST_TOKEN"/
  );
  assert.match((await cli("whoami")).stdout, /strategy: bearer/);
  assert.deepEqual(apiAuth, ["Bearer local-hs256"]);
});
