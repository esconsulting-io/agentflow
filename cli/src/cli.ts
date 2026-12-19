#!/usr/bin/env node
import { spawn } from "node:child_process";
import { mkdirSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline/promises";
import { stdin as input, stdout as output } from "node:process";

import { createRequire } from "node:module";
import { Command } from "commander";
import { parse, stringify } from "smol-toml";

import {
  authenticatedFetch,
  createClient,
  listAgentsApiV1AgentsGet,
  getAgentApiV1AgentsAgentIdGet,
  listAgentToolsApiV1AgentsAgentIdToolsGet,
  listAllConversationsApiV1ConversationsGet,
  getConversationApiV1ConversationsConversationIdGet,
  createConversationApiV1ConversationsPost,
  listConversationMessagesApiV1ConversationsConversationIdMessagesGet,
  deleteConversationApiV1ConversationsConversationIdDelete,
  getPendingApprovalsApiV1ApprovalsPendingGet,
  respondToApprovalApiV1ApprovalsApprovalIdRespondPost,
  streamChatWithAgentApiV1AgentsAgentIdChatPost,
  type RunStreamEvent,
  DEFAULT_AUDIENCE,
  DEFAULT_CLI_CLIENT_ID_ENV,
  DEFAULT_CREDENTIALS_PATH,
  DevBypass,
  M2MClientCredentials,
  UserBearer,
  discoverOidcProvider,
  loadProfile,
} from "@es-agentflow/sdk";

function asRecord(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  return value as Record<string, unknown>;
}

interface CredentialsFile {
  profiles: Record<string, Record<string, unknown>>;
}

interface GlobalOptions {
  profile?: string;
}

export async function main(argv = process.argv): Promise<void> {
  const program = new Command();
  const { version } = createRequire(import.meta.url)("../package.json") as { version: string };
  program.name("agentflow").description("AgentFlow CLI").showHelpAfterError().version(version);

  program
    .command("login")
    .description("Authenticate and save a profile")
    .requiredOption("-e, --endpoint <url>", "AgentFlow API endpoint URL")
    .option("-p, --profile <profile>", "Profile to write to", "default")
    .option("-m, --method <method>", "Auth method: device, m2m, bearer, or dev", "device")
    .option("--client-id <clientId>", "OAuth client ID", process.env[DEFAULT_CLI_CLIENT_ID_ENV])
    .option(
      "--issuer <url>",
      "OpenID Connect issuer; the device and token endpoints are discovered from it"
    )
    .option("--token-url <url>", "OAuth2 token endpoint, instead of --issuer")
    .option(
      "--device-auth-url <url>",
      "OAuth2 device authorization endpoint (device login with --token-url, or to override discovery)"
    )
    .option(
      "--audience <audience>",
      "API audience to request, when your identity provider needs one"
    )
    .option("--token-env <name>", "Bearer login: read the token from this environment variable")
    .option("--auth0-domain <domain>", "Deprecated: use --issuer https://<domain>/")
    .action(async (options: LoginOptions) => {
      await login(options);
    });

  program
    .command("logout")
    .description("Remove a saved profile")
    .option("-p, --profile <profile>", "Profile to remove", "default")
    .option("-y, --yes", "Skip confirmation", false)
    .action(async (options: { profile: string; yes: boolean }) => {
      await logout(options.profile, options.yes);
    });

  program
    .command("whoami")
    .description("Show the current profile endpoint and auth principal")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action((options: GlobalOptions) => {
      const name = options.profile ?? "default";
      const saved = readCredentials(DEFAULT_CREDENTIALS_PATH).profiles[name];
      describeProfile(loadProfile(name), String(saved?.["strategy"] ?? "user"));
    });

  const profiles = program.command("profiles").description("Manage credential profiles");
  profiles
    .command("list")
    .description("List saved profiles")
    .action(() => {
      const credentials = readCredentials(DEFAULT_CREDENTIALS_PATH);
      console.table(
        Object.entries(credentials.profiles).map(([name, cfg]) => ({
          name,
          endpoint: String(cfg["endpoint"] ?? ""),
          strategy: String(cfg["strategy"] ?? "user"),
          tenant: String(cfg["tenant"] ?? ""),
        }))
      );
    });
  profiles
    .command("show")
    .description("Print a profile with secrets masked")
    .argument("<name>", "Profile name")
    .action((name: string) => {
      const cfg = readCredentials(DEFAULT_CREDENTIALS_PATH).profiles[name];
      if (!cfg) {
        throw new Error(`Profile '${name}' not found.`);
      }
      console.log(JSON.stringify(maskSecrets(cfg), null, 2));
    });

  const agents = program.command("agents").description("Manage and run agents");
  agents
    .command("list")
    .description("List every agent in the tenant")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(async (options: GlobalOptions) => {
      const client = loadClient(options.profile);
      const rows = (await listAgentsApiV1AgentsGet({ client, throwOnError: true })).data;
      console.table(
        rows.map((agent) => ({
          name: agent.name,
          id: agent.id,
          description: agent.description ?? "",
        }))
      );
    });
  agents
    .command("get")
    .description("Print one agent config by UUID")
    .argument("<agentId>", "Agent UUID")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(async (agentId: string, options: GlobalOptions) => {
      const client = loadClient(options.profile);
      console.log(
        JSON.stringify(
          (
            await getAgentApiV1AgentsAgentIdGet({
              client,
              path: { agent_id: agentId },
              throwOnError: true,
            })
          ).data,
          jsonReplacer,
          2
        )
      );
    });
  agents
    .command("run")
    .description("Run a single-turn agent by name or UUID")
    .argument("<agentId>", "Agent name or UUID")
    .argument("<message>", "User message")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .option("--no-stream", "Collect the response before printing")
    .action(
      async (agentId: string, message: string, options: GlobalOptions & { stream: boolean }) => {
        const client = loadClient(options.profile);
        const agent = await resolveAgent(client, agentId);
        const conversation = await createConversation(client, agent.id);
        let text = "";
        for await (const event of turn(client, agent.id, conversation.id, message)) {
          if (options.stream) printEvent(event);
          else if (
            event.type === "delta" &&
            typeof event.content === "string" &&
            event.metadata?.content_type !== "reasoning"
          )
            text += event.content;
          else if (
            event.type === "end" &&
            typeof event.content === "object" &&
            event.content &&
            "result" in event.content &&
            typeof event.content.result === "string"
          )
            text = event.content.result;
          else if (event.type === "error") throw new Error(String(event.content));
        }
        if (!options.stream) console.log(text);
      }
    );

  const tools = program.command("tools").description("List tools registered on an agent");
  tools
    .command("list")
    .argument("<agentId>", "Agent UUID")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(async (agentId: string, options: GlobalOptions) => {
      const client = loadClient(options.profile);
      console.table(
        (
          await listAgentToolsApiV1AgentsAgentIdToolsGet({
            client,
            path: { agent_id: agentId },
            throwOnError: true,
          })
        ).data.map((tool) => ({
          name: tool.name,
          id: tool.id,
          group: tool.group ?? "",
          approval: tool.approval_required === true ? "yes" : "no",
        }))
      );
    });

  const conversations = program
    .command("conversations")
    .description("List and inspect conversations");
  conversations
    .command("list")
    .option("-a, --agent <agentId>", "Filter by agent name or id")
    .option("-n, --limit <limit>", "Limit", parseIntOption, 20)
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(async (options: GlobalOptions & { agent?: string; limit: number }) => {
      const client = loadClient(options.profile);
      const agentId = options.agent ? (await resolveAgent(client, options.agent)).id : undefined;
      const page = (
        await listAllConversationsApiV1ConversationsGet({
          client,
          throwOnError: true,
          query: {
            ...(agentId ? { agent_id: agentId } : {}),
            limit: options.limit,
          },
        })
      ).data;
      console.table(
        page.conversations.map((conversation) => ({
          id: conversation.id,
          agent: conversation.agent_id ?? "",
          title: conversation.title ?? "",
          updated: conversation.updated_at ?? "",
        }))
      );
    });
  conversations
    .command("get")
    .argument("<conversationId>", "Conversation ID")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(async (conversationId: string, options: GlobalOptions) => {
      const client = loadClient(options.profile);
      await printConversation(client, conversationId);
    });
  conversations
    .command("delete")
    .argument("<conversationId>", "Conversation ID")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .option("-y, --yes", "Skip confirmation", false)
    .action(async (conversationId: string, options: GlobalOptions & { yes: boolean }) => {
      if (!options.yes && !(await confirm(`Delete conversation ${conversationId}?`))) {
        return;
      }
      const client = loadClient(options.profile);
      await deleteConversationApiV1ConversationsConversationIdDelete({
        client,
        path: { conversation_id: conversationId },
        throwOnError: true,
      });
      console.log(`Deleted ${conversationId}`);
    });

  const approvals = program
    .command("approvals")
    .description("List and respond to pending approvals");
  approvals
    .command("list")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(async (options: GlobalOptions) => {
      const client = loadClient(options.profile);
      const page = (
        await getPendingApprovalsApiV1ApprovalsPendingGet({ client, throwOnError: true })
      ).data;
      console.table(
        page.approvals.map((approval) => ({
          id: approval.id,
          tool: approval.tool_name,
          conversation: approval.conversation_id ?? "",
          created: approval.timestamp ?? "",
        }))
      );
    });
  approvals
    .command("respond")
    .argument("<approvalId>", "Approval ID")
    .requiredOption("--decide <decision>", "approve or deny")
    .option("--reason <reason>", "Optional reason")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .action(
      async (approvalId: string, options: GlobalOptions & { decide: string; reason?: string }) => {
        const decision =
          options.decide === "approve" ? "approved" : options.decide === "deny" ? "denied" : null;
        if (decision === null) {
          throw new Error("--decide must be approve or deny");
        }
        const client = loadClient(options.profile);
        await respondToApprovalApiV1ApprovalsApprovalIdRespondPost({
          client,
          path: { approval_id: approvalId },
          throwOnError: true,
          body: {
            status: decision,
            ...(options.reason ? { reason: options.reason } : {}),
          },
        });
        console.log(`Approval ${approvalId}: ${decision}`);
      }
    );

  program
    .command("chat")
    .description("Interactive chat REPL against the default agent")
    .argument("[agentId]", "Optional agent name or UUID override")
    .option(
      "-p, --profile <profile>",
      "Profile name",
      process.env["AGENTFLOW_PROFILE"] ?? "default"
    )
    .option("-c, --conversation <conversationId>", "Resume an existing conversation")
    .action(
      async (agentId: string | undefined, options: GlobalOptions & { conversation?: string }) => {
        await chat(agentId, options);
      }
    );

  await program.parseAsync(argv);
}

interface LoginOptions {
  endpoint: string;
  profile: string;
  method: string;
  clientId?: string;
  issuer?: string;
  tokenUrl?: string;
  deviceAuthUrl?: string;
  audience?: string;
  tokenEnv?: string;
  auth0Domain?: string;
}

/** Token endpoint settings saved in a profile: exactly one of `issuer` or `token_url`. */
type SavedTokenEndpoint = { issuer: string } | { token_url: string };

interface LoginEndpoints {
  saved: SavedTokenEndpoint;
  audience: string | undefined;
  legacy: { tokenUrl: string; deviceAuthUrl: string } | null;
}

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

function requireHttpsUrl(value: string, flag: string): string {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`${flag} must be an absolute URL, got '${value}'.`);
  }
  if (
    url.protocol !== "https:" &&
    !(url.protocol === "http:" && LOOPBACK_HOSTS.has(url.hostname))
  ) {
    throw new Error(`${flag} must use https (http is allowed only for localhost), got '${value}'.`);
  }
  return value;
}

function rejectUnusedLoginFlags(options: LoginOptions): void {
  const unused: string[] = [];
  if (options.method !== "device" && options.deviceAuthUrl) unused.push("--device-auth-url");
  if (options.method !== "bearer" && options.tokenEnv) unused.push("--token-env");
  if (options.method === "bearer" || options.method === "dev") {
    if (options.issuer) unused.push("--issuer");
    if (options.tokenUrl) unused.push("--token-url");
    if (options.audience) unused.push("--audience");
    if (options.auth0Domain !== undefined) unused.push("--auth0-domain");
  }
  if (unused.length > 0) {
    throw new Error(`${unused.join(", ")} cannot be used with --method ${options.method}.`);
  }
}

function resolveLoginEndpoints(options: LoginOptions, method: string): LoginEndpoints {
  if (options.auth0Domain !== undefined) {
    if (options.issuer || options.tokenUrl || options.deviceAuthUrl) {
      throw new Error(
        "Pass either the deprecated --auth0-domain or --issuer/--token-url/--device-auth-url, not both."
      );
    }
    console.warn(
      `Warning: --auth0-domain is deprecated and will be removed. Use --issuer https://${options.auth0Domain}/ instead.`
    );
    if (!/^[A-Za-z0-9.-]+$/.test(options.auth0Domain)) {
      throw new Error(
        `--auth0-domain must be a bare host name such as tenant.us.auth0.com, got '${options.auth0Domain}'.`
      );
    }
    const base = `https://${options.auth0Domain}`;
    return {
      saved: { token_url: `${base}/oauth/token` },
      // The deprecated alias keeps the audience it always defaulted to.
      audience: options.audience ?? DEFAULT_AUDIENCE,
      legacy: { tokenUrl: `${base}/oauth/token`, deviceAuthUrl: `${base}/oauth/device/code` },
    };
  }
  if (options.issuer && options.tokenUrl) {
    throw new Error(
      "Pass either --issuer (the token endpoint is discovered) or --token-url, not both."
    );
  }
  if (options.tokenUrl) {
    return {
      saved: { token_url: requireHttpsUrl(options.tokenUrl, "--token-url") },
      audience: options.audience,
      legacy: null,
    };
  }
  if (options.issuer) {
    return {
      saved: { issuer: requireHttpsUrl(options.issuer, "--issuer") },
      audience: options.audience,
      legacy: null,
    };
  }
  throw new Error(
    method === "device"
      ? "Device login needs your identity provider: pass --issuer <url> (OpenID Connect discovery), or --device-auth-url <url> and --token-url <url>."
      : `${method} login needs your identity provider's token endpoint: pass --issuer <url> or --token-url <url>.`
  );
}

async function login(options: LoginOptions): Promise<void> {
  rejectUnusedLoginFlags(options);
  const credentials = readCredentials(DEFAULT_CREDENTIALS_PATH);
  let cfg: Record<string, unknown>;
  if (options.method === "device") {
    if (!options.clientId) {
      throw new Error(`--client-id or ${DEFAULT_CLI_CLIENT_ID_ENV} is required for device login.`);
    }
    const endpoints = resolveLoginEndpoints(options, "device");
    const { tokenUrl, deviceAuthUrl } =
      endpoints.legacy ?? (await deviceEndpoints(endpoints, options));
    cfg = await deviceLogin({
      client_id: options.clientId,
      audience: endpoints.audience,
      token_url: tokenUrl,
      device_auth_url: deviceAuthUrl,
    });
    cfg["endpoint"] = options.endpoint;
    Object.assign(cfg, endpoints.saved);
    if (endpoints.audience !== undefined) cfg["audience"] = endpoints.audience;
  } else if (options.method === "m2m") {
    const endpoints = resolveLoginEndpoints(options, "m2m");
    const clientId = options.clientId ?? (await prompt("Client ID"));
    cfg = {
      endpoint: options.endpoint,
      strategy: "m2m",
      client_id: clientId,
      client_secret: await prompt("Client secret"),
      tenant: await prompt("Tenant (sent as x-agentflow-tenant)"),
      on_behalf_of: await prompt("Acting user ID (sent as x-agentflow-user-id)"),
      ...endpoints.saved,
      ...(endpoints.audience !== undefined ? { audience: endpoints.audience } : {}),
    };
  } else if (options.method === "bearer") {
    cfg = options.tokenEnv
      ? { endpoint: options.endpoint, strategy: "bearer", access_token_env: options.tokenEnv }
      : {
          endpoint: options.endpoint,
          strategy: "bearer",
          access_token: await prompt("Bearer token"),
        };
  } else if (options.method === "dev") {
    cfg = { endpoint: options.endpoint, strategy: "dev" };
  } else {
    throw new Error(`Unknown --method '${options.method}' (expected device, m2m, bearer, or dev).`);
  }
  credentials.profiles[options.profile] = cfg;
  writeCredentials(DEFAULT_CREDENTIALS_PATH, credentials);
  console.log(`Saved profile '${options.profile}' to ${DEFAULT_CREDENTIALS_PATH}`);
}

async function deviceEndpoints(
  endpoints: LoginEndpoints,
  options: LoginOptions
): Promise<{ tokenUrl: string; deviceAuthUrl: string }> {
  const explicitDevice = options.deviceAuthUrl
    ? requireHttpsUrl(options.deviceAuthUrl, "--device-auth-url")
    : undefined;
  if ("token_url" in endpoints.saved) {
    if (!explicitDevice) {
      throw new Error("Device login with --token-url also needs --device-auth-url <url>.");
    }
    return { tokenUrl: endpoints.saved.token_url, deviceAuthUrl: explicitDevice };
  }
  const metadata = await discoverOidcProvider(endpoints.saved.issuer);
  const deviceAuthUrl = explicitDevice ?? metadata.device_authorization_endpoint;
  if (!deviceAuthUrl) {
    throw new Error(
      `${endpoints.saved.issuer} does not advertise a device_authorization_endpoint; pass --device-auth-url <url>.`
    );
  }
  return { tokenUrl: metadata.token_endpoint, deviceAuthUrl };
}

async function deviceLogin(options: {
  client_id: string;
  audience: string | undefined;
  token_url: string;
  device_auth_url: string;
}): Promise<Record<string, unknown>> {
  const codeResponse = await fetch(options.device_auth_url, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      client_id: options.client_id,
      ...(options.audience !== undefined ? { audience: options.audience } : {}),
      scope: "openid profile email offline_access",
    }),
  });
  if (!codeResponse.ok) {
    throw new Error(
      `Device authorization request failed (${codeResponse.status}): ${await codeResponse.text()}`
    );
  }
  const device = asRecord(await codeResponse.json(), "device code response");
  const verificationUrl = String(device["verification_uri_complete"] ?? device["verification_uri"]);
  const userCode = String(device["user_code"]);
  console.log(`Open this URL in your browser:\n\n${verificationUrl}\n\nUser code: ${userCode}`);
  openBrowser(verificationUrl);

  const interval = typeof device["interval"] === "number" ? device["interval"] : 5;
  const deadline =
    Date.now() + (typeof device["expires_in"] === "number" ? device["expires_in"] : 900) * 1000;
  while (Date.now() < deadline) {
    await delay(interval * 1000);
    const tokenResponse = await fetch(options.token_url, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "urn:ietf:params:oauth:grant-type:device_code",
        device_code: String(device["device_code"]),
        client_id: options.client_id,
      }),
    });
    const payload = asRecord(await tokenResponse.json(), "token poll response");
    if (tokenResponse.ok) {
      const token = payload["access_token"];
      if (typeof token !== "string") {
        throw new Error("Token response did not include access_token");
      }
      const cfg: Record<string, unknown> = {
        strategy: "user",
        access_token: token,
        client_id: options.client_id,
      };
      if (typeof payload["refresh_token"] === "string") {
        cfg["refresh_token"] = payload["refresh_token"];
      }
      return cfg;
    }
    const error = payload["error"];
    if (error === "authorization_pending") {
      continue;
    }
    if (error === "slow_down") {
      await delay(5000);
      continue;
    }
    throw new Error(
      `Device login failed: ${String(payload["error_description"] ?? error ?? payload)}`
    );
  }
  throw new Error("Device login timed out before the user authorized.");
}

async function logout(profile: string, yes: boolean): Promise<void> {
  const credentials = readCredentials(DEFAULT_CREDENTIALS_PATH);
  if (!credentials.profiles[profile]) {
    console.log(`Profile '${profile}' is not saved.`);
    return;
  }
  if (!yes && !(await confirm(`Remove profile '${profile}' from ${DEFAULT_CREDENTIALS_PATH}?`))) {
    return;
  }
  delete credentials.profiles[profile];
  writeCredentials(DEFAULT_CREDENTIALS_PATH, credentials);
  console.log(`Removed profile '${profile}'`);
}

async function chat(
  agentId: string | undefined,
  options: GlobalOptions & { conversation?: string }
): Promise<void> {
  const client = loadClient(options.profile);
  const rl = createInterface({ input, output });
  try {
    const conversation = options.conversation
      ? (
          await getConversationApiV1ConversationsConversationIdGet({
            client,
            path: { conversation_id: options.conversation },
            throwOnError: true,
          })
        ).data
      : await createConversation(
          client,
          agentId ? (await resolveAgent(client, agentId)).id : undefined
        );
    if (!conversation.agent_id) throw new Error("Conversation has no assigned agent");
    console.log(`Chatting with ${agentId ?? "default agent"}   conversation_id=${conversation.id}`);
    while (true) {
      const message = await rl.question("you> ");
      if (!message.trim()) {
        continue;
      }
      process.stdout.write("agent> ");
      for await (const event of turn(client, conversation.agent_id, conversation.id, message)) {
        printEvent(event);
      }
      process.stdout.write("\n");
    }
  } catch (error) {
    if (isReadlineExit(error)) {
      return;
    }
    throw error;
  } finally {
    rl.close();
  }
}

function loadClient(profile?: string) {
  const { endpoint, strategy, name } = loadProfile(profile ?? "default");
  let previous = strategy instanceof UserBearer ? strategy.token : undefined;
  const fetch = authenticatedFetch(strategy, globalThis.fetch, () => {
    if (!(strategy instanceof UserBearer)) return;
    const credentials = readCredentials(DEFAULT_CREDENTIALS_PATH);
    const saved = credentials.profiles[name];
    if (
      !saved ||
      saved.endpoint !== endpoint ||
      (saved.strategy ?? "user") !== "user" ||
      (saved.access_token ?? saved.api_key) !== previous
    )
      return;
    previous = strategy.token;
    saved.access_token = strategy.token;
    if (strategy.refresh_token) saved.refresh_token = strategy.refresh_token;
    writeCredentials(DEFAULT_CREDENTIALS_PATH, credentials);
  });
  return createClient({ baseUrl: endpoint, fetch });
}
type Client = ReturnType<typeof loadClient>;

async function resolveAgent(client: Client, identifier: string) {
  const { data } = await listAgentsApiV1AgentsGet({ client, throwOnError: true });
  const agent = data.find((item) => item.id === identifier || item.name === identifier);
  if (!agent) throw new Error(`Agent ${identifier} was not found`);
  return agent;
}

async function createConversation(client: Client, agent_id?: string) {
  const { data } = await createConversationApiV1ConversationsPost({
    client,
    body: { agent_id },
    throwOnError: true,
  });
  return data.conversation;
}

function turn(client: Client, agent_id: string, conversation_id: string, message: string) {
  return streamChatWithAgentApiV1AgentsAgentIdChatPost({
    client,
    path: { agent_id },
    body: { conversation_id, message_id: crypto.randomUUID(), message, stream: true },
  });
}

function readCredentials(path: string): CredentialsFile {
  try {
    const raw = asRecord(parse(readFileSync(path, "utf8")), "credentials");
    const profiles = raw["profiles"];
    return { profiles: isProfileMap(profiles) ? profiles : {} };
  } catch (error) {
    if (error instanceof Error && "code" in error && error.code === "ENOENT") {
      return { profiles: {} };
    }
    throw error;
  }
}

function writeCredentials(path: string, credentials: CredentialsFile): void {
  mkdirSync(dirname(path), { recursive: true });
  const temporary = `${path}.${crypto.randomUUID()}.tmp`;
  try {
    writeFileSync(temporary, stringify(credentials), { mode: 0o600, flag: "wx" });
    renameSync(temporary, path);
  } finally {
    rmSync(temporary, { force: true });
  }
}

function describeProfile(profile: ReturnType<typeof loadProfile>, kind: string): void {
  const strategy = profile.strategy;
  console.log(`profile: ${profile.name}`);
  console.log(`endpoint: ${profile.endpoint}`);
  console.log(`strategy: ${kind}`);
  if (strategy instanceof UserBearer) {
    console.log(`refresh_token: ${strategy.refresh_token ? "present" : "missing"}`);
    console.log(`token endpoint: ${strategy.token_url ?? strategy.issuer ?? "not configured"}`);
  } else if (strategy instanceof M2MClientCredentials) {
    console.log(`tenant: ${strategy.tenant}`);
    console.log(`on_behalf_of: ${strategy.on_behalf_of}`);
    console.log(`token endpoint: ${strategy.token_url ?? strategy.issuer ?? ""}`);
  } else if (strategy instanceof DevBypass) {
    console.log("auth: none (the server must run with DEV_AUTH_BYPASS=true)");
  }
}

async function printConversation(client: Client, conversation_id: string) {
  const path = { conversation_id };
  const { data } = await getConversationApiV1ConversationsConversationIdGet({
    client,
    path,
    throwOnError: true,
  });
  console.log(
    `Conversation ${data.id}\nagent_id: ${data.agent_id ?? ""}\ntitle: ${data.title ?? ""}`
  );
  let cursor: string | null | undefined;
  do {
    const { data: page } =
      await listConversationMessagesApiV1ConversationsConversationIdMessagesGet({
        client,
        path,
        query: { limit: 500, cursor },
        throwOnError: true,
      });
    if (!cursor) console.log(`messages: ${page.total}\n`);
    for (const message of page.messages)
      console.log(`${message.role.toUpperCase()}: ${message.content}`);
    cursor = page.next_cursor;
  } while (cursor);
}

function printEvent(event: RunStreamEvent): void {
  if (
    event.type === "delta" &&
    typeof event.content === "string" &&
    event.metadata?.content_type !== "reasoning"
  ) {
    process.stdout.write(event.content);
  } else if (event.type === "start" && event.content && typeof event.content === "object") {
    const content = asRecord(event.content, "start frame");
    const role =
      event.metadata?.role ??
      event.metadata?.call_type ??
      event.metadata?.executable_type ??
      content.role ??
      content.call_type ??
      content.executable_type;
    const name = content.name ?? event.metadata?.display_name ?? "";
    if (role === "tool" || role === "sub_tool")
      console.log(`\n-> tool ${name}(${short(content.input)})`);
    if (role === "sub_agent" || role === "sub-agent" || role === "subagent")
      console.log(`\n-> sub-agent ${name}`);
  } else if (event.type === "end" || event.type === "run_cancelled") {
    process.stdout.write("\n");
  } else if (event.type === "error") {
    throw new Error(
      typeof event.content === "string" ? event.content : JSON.stringify(event.content)
    );
  } else if (event.type === "approval_required") {
    console.log("\napproval required:", event.content);
  }
}

function maskSecrets(cfg: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(cfg).map(([key, value]) => [
      key,
      key.includes("secret") || key.includes("token") || key === "api_key" ? "***" : value,
    ])
  );
}

function isProfileMap(value: unknown): value is Record<string, Record<string, unknown>> {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value) &&
    Object.values(value).every(
      (item) => typeof item === "object" && item !== null && !Array.isArray(item)
    )
  );
}

function parseIntOption(value: string): number {
  const parsed = Number.parseInt(value, 10);
  if (!Number.isFinite(parsed)) {
    throw new Error(`Invalid integer: ${value}`);
  }
  return parsed;
}

async function prompt(question: string): Promise<string> {
  const rl = createInterface({ input, output });
  try {
    return await rl.question(`${question}: `);
  } finally {
    rl.close();
  }
}

async function confirm(question: string): Promise<boolean> {
  const answer = (await prompt(`${question} [y/N]`)).trim().toLowerCase();
  return answer === "y" || answer === "yes";
}

function openBrowser(url: string): void {
  const command =
    process.platform === "darwin" ? "open" : process.platform === "win32" ? "cmd" : "xdg-open";
  const args = process.platform === "win32" ? ["/c", "start", "", url] : [url];
  const child = spawn(command, args, { detached: true, stdio: "ignore" });
  child.unref();
}

function short(value: unknown, limit = 60): string {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length <= limit ? text : `${text.slice(0, limit - 1)}...`;
}

function delay(milliseconds: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function jsonReplacer(_key: string, value: unknown): unknown {
  return value instanceof Date ? value.toISOString() : value;
}

function isReadlineExit(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

function isCliEntrypoint(argvPath: string | undefined): boolean {
  if (!argvPath) {
    return false;
  }
  const modulePath = fileURLToPath(import.meta.url);
  try {
    return realpathSync(argvPath) === modulePath;
  } catch {
    return argvPath === modulePath;
  }
}

if (isCliEntrypoint(process.argv[1])) {
  main().catch((error: unknown) => {
    if (error instanceof Error) {
      console.error(`Error: ${error.message}`);
    } else {
      console.error(`Error: ${typeof error === "object" ? JSON.stringify(error) : String(error)}`);
    }
    process.exitCode = 1;
  });
}
