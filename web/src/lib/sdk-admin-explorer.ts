import {isTenantAdminScope} from "./agents/grant.ts";
import type {WorkspaceSession} from './core-session.ts';
import { AgentFlowError, AuthenticationError } from "./responses/errors.ts";
import { type ScopePath } from "./responses/resources/admin_scopes.ts";
import {
  createClient, getSettingsApiV1SettingsGet, getTopicsApiV1ConversationTopicsGet,
  listAllConversationsApiV1ConversationsGet, getConversationTimelineApiV1ConversationsConversationIdTimelineGet,
  getAssignmentsApiV1ConversationTopicsAssignmentsPost, getConversationInfoViewApiV1ConversationsConversationIdInfoGet,
  getConversationContextUsageDetailApiV1ConversationsConversationIdContextUsageCallIdGet,
} from "@es-agentflow/sdk";
import { isLocalSession } from "./local-session.ts";
import { auth0PrincipalId, tokenGrants } from "./agents/grant.ts";
import { explorerIdentifier } from "./admin-explorer-route.ts";
import { scopeSelectionHeaders } from "./scoped-sdk.ts";
import {
  ExplorerAccessError, ExplorerUnavailableError, explorerObject,
  parseExplorerContext, parseExplorerDetail, parseExplorerInfo, parseExplorerList, parseExplorerTopics,
  type ExplorerRepository, type ExplorerTopic,
} from "./admin-explorer.ts";

const denied = (error: unknown) => error instanceof AgentFlowError && error.status_code === 403;

export function createSdkAdminExplorer(options: {
  client: WorkspaceSession;
  verifiedTenantAdmin: boolean;
  scope?: ScopePath | null;
  fetch?: typeof fetch;
}): ExplorerRepository {
  const { client } = options;
  const tenant = new Headers(client.transport.extra_headers).get("x-agentflow-tenant");
  const conversationRead = { query: { scope: "tenant" as const }, headers: scopeSelectionHeaders(options.scope ?? null) };
  const lifetime = new AbortController();
  let session: { tenant: string; user: string } | null = null;
  let authorized = false;

  async function operation<T>(
    signal: AbortSignal,
    work: (sdk: ReturnType<typeof createClient>, tenant: string, signal: AbortSignal, knownAdmin: boolean) => Promise<T>,
    verifying = false,
  ) {
    const combined = AbortSignal.any([signal, lifetime.signal]);
    combined.throwIfAborted();
    if (!verifying && !authorized) throw new ExplorerAccessError();
    const headers = new Headers(await client.auth.headers());
    combined.throwIfAborted();
    const token = headers.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
    if (!token && !isLocalSession(client)) throw new AuthenticationError("Sign in to open Explorer.", { status_code: 401 });
    const grants = tokenGrants(token);
    const boundRole = options.verifiedTenantAdmin && tenant !== null;
    const knownAdmin = isLocalSession(client) || boundRole || isTenantAdminScope(grants);
    if (grants !== null && !knownAdmin) throw new ExplorerAccessError();

    const currentTenant = new Headers(client.transport.extra_headers).get("x-agentflow-tenant");
    if (currentTenant !== tenant) throw new ExplorerAccessError();
    const requestHeaders = new Headers();
    if (token) requestHeaders.set("authorization", "Bearer " + token);
    if (tenant) requestHeaders.set("x-agentflow-tenant", tenant);
    const sdk = createClient({
      baseUrl: client.endpoint, headers: requestHeaders, throwOnError: true,
      fetch: async (input, init) => {
        const request = new Request(input, init);
        const signal = AbortSignal.any([combined, request.signal, AbortSignal.timeout(Math.ceil(client.transport.timeout * 1000))]);
        const response = await (options.fetch ?? fetch)(request.url, {
          method: request.method, headers: request.headers, signal, redirect: "error",
          body: request.body ? await request.text() : undefined,
        });
        if (response.status === 401) throw new AuthenticationError("Explorer authentication changed.", {status_code:401});
        if (!response.ok) throw new AgentFlowError("Explorer request failed.", {status_code:response.status, response});
        return response;
      },
    });
    const identity = explorerObject((await getSettingsApiV1SettingsGet({client:sdk,signal:combined})).data);
    combined.throwIfAborted();
    const { tenant_name: returnedTenant, user_id: preferenceOwner } = identity;
    const user = preferenceOwner === null && token ? auth0PrincipalId(token) : preferenceOwner;
    if (typeof returnedTenant !== "string" || !returnedTenant || typeof user !== "string" || !user ||
      tenant !== null && returnedTenant !== tenant ||
      session && (session.tenant !== returnedTenant || session.user !== user)) {
      lifetime.abort();
      throw new ExplorerAccessError();
    }
    session = { tenant: returnedTenant, user };

    const result = await work(sdk, returnedTenant, combined, knownAdmin);
    combined.throwIfAborted();
    if (!verifying && !authorized) throw new ExplorerAccessError();
    return result;
  }

  function conversationPath(id: string) {
    if (!explorerIdentifier(id)) throw new ExplorerUnavailableError();
    return {conversation_id:id};
  }

  async function optional<T>(work: () => Promise<T>, signal: AbortSignal) {
    try { return await work(); }
    catch (error) {
      signal.throwIfAborted();
      if (error instanceof AgentFlowError && error.status_code === 401) throw error;
      return null;
    }
  }

  return {
    mode: "live",
    retire() { authorized = false; lifetime.abort(); },
    async authorize(signal) {
      try {
        return await operation(signal, async (sdk, _tenant, active, knownAdmin) => {
          const [topicsResult, names] = await Promise.all([
            getTopicsApiV1ConversationTopicsGet({client:sdk,signal:active}).then(
              response => ({ ok: true as const, value: parseExplorerTopics(explorerObject(response.data).topics) }),
              error => ({ ok: false as const, error }),
            ),
            optional(async () => {
              const names = explorerObject((await sdk.get({url:"/api/v1/tenant/agents/display-names",signal:active})).data);
              if (!Array.isArray(names.agents)) throw new Error("Agent labels are unavailable.");
              return new Map(names.agents.flatMap(value => {
                const item = explorerObject(value), name = item.override_display_name ?? item.default_display_name ?? item.name;
                return typeof item.id === "string" && typeof name === "string" && name.trim() ? [[item.id, name] as const] : [];
              }));
            }, active),
          ]);
          let topics: ExplorerTopic[] | null;
          if (topicsResult.ok) {
            topics = topicsResult.value;
          } else {
            active.throwIfAborted();
            const error = topicsResult.error;
            if (denied(error)) throw new ExplorerAccessError();
            if (!knownAdmin || error instanceof AgentFlowError && error.status_code === 401) throw error;
            topics = null;
          }
          active.throwIfAborted();
          authorized = true;
          return { topics, agentNames: names ?? new Map() };
        }, true);
      } catch (error) {
        if (!signal.aborted) authorized = false;
        throw error;
      }
    },
    async list(filters, position, signal) {
      try {
        return await operation(signal, async (sdk, tenant, active) => {
          if (position && "preview" in position) throw new Error("Invalid live pagination.");
          const { ownerIds, feedback, topicId, createdFrom, createdBefore } = filters;
          const params = {
            ...conversationRead.query, limit: 50, exclude_origin_type: "agent_lab,system_chat",
            ...(ownerIds.length > 1 ? { owner_user_ids: ownerIds.join(",") } : ownerIds.length ? { owner_user_id: ownerIds[0] } : {}),
            ...(feedback ? { feedback } : {}), ...(topicId ? { topic_id: topicId } : {}),
            ...(createdFrom ? { created_from: createdFrom } : {}), ...(createdBefore ? { created_before: createdBefore } : {}),
            ...position,
          };
          return parseExplorerList((await listAllConversationsApiV1ConversationsGet({client:sdk,...conversationRead,query:params,signal:active})).data, tenant, position);
        });
      } catch (error) {
        if (denied(error)) { authorized = false; throw new ExplorerAccessError(); }
        throw error;
      }
    },
    async detail(id, signal) {
      try {
        return await operation(signal, async (sdk, tenant, active) => parseExplorerDetail(
          (await getConversationTimelineApiV1ConversationsConversationIdTimelineGet({client:sdk,...conversationRead,path:conversationPath(id),signal:active})).data, id, tenant));
      } catch (error) {
        if (error instanceof AgentFlowError && [403, 404].includes(error.status_code ?? 0)) throw new ExplorerUnavailableError();
        throw error;
      }
    },
    async assignments(ids, signal) {
      return operation(signal, async (sdk, _tenant, active) => {
        const result = new Map<string, ExplorerTopic[]>();
        for (let index = 0; index < ids.length; index += 100) {
          const batch = ids.slice(index, index + 100);
          if (batch.some(id => !explorerIdentifier(id))) throw new ExplorerUnavailableError();
          const response = explorerObject((await getAssignmentsApiV1ConversationTopicsAssignmentsPost({client:sdk,body:{conversation_ids:batch},signal:active})).data);
          for (const id of batch) if (Object.hasOwn(response, id)) result.set(id, parseExplorerTopics(response[id]));
        }
        return result;
      });
    },
    async info(id, signal) {
      return operation(signal, async (sdk, tenant, active) => parseExplorerInfo(
        (await getConversationInfoViewApiV1ConversationsConversationIdInfoGet({client:sdk,...conversationRead,path:conversationPath(id),signal:active})).data, id, tenant));
    },
    async context(id, callId, signal) {
      if (!explorerIdentifier(callId)) throw new ExplorerUnavailableError();
      return operation(signal, async (sdk, tenant, active) => parseExplorerContext(
        (await getConversationContextUsageDetailApiV1ConversationsConversationIdContextUsageCallIdGet({client:sdk,path:{...conversationPath(id),call_id:callId},signal:active})).data, id, callId, tenant));
    },
  };
}
