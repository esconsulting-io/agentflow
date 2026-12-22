import {
  createTopicApiV1ConversationTopicsCatalogPost, getLlmConfigurationsApiV1LlmConfigGet,
  getLlmModelOptionsApiV1LlmConfigModelOptionsGet, getSettingsApiV1SettingsGet,
  getTopicsApiV1ConversationTopicsGet, setLlmHelperModelsApiV1LlmConfigHelperModelsPut,
  updateSettingsApiV1ConversationTopicsSettingsPut, updateTopicApiV1ConversationTopicsCatalogTopicIdPut,
} from "@es-agentflow/sdk";
import { parseConversationTopicOverview } from "./responses/topics.ts";
import { parseLlmAdminConfigurationList, parseLlmAdminModelOptions } from "./responses/models.ts";
import { parseTenantSettingsResponse } from "./responses/settings.ts";
import { principalId, isTenantAdminScope, tokenGrants } from "./agents/grant.ts";
import { isLocalSession } from "./local-session.ts";
import { coreSession, type WorkspaceSession } from "./core-session.ts";
import { reservedTopicId, TaggingModelConflict, TopicsAccessError, TopicsRequestError, type TaggingModel, type TopicsRepository } from "./conversation-topics.ts";
import { tenantHeader } from "./standalone-access.ts";
import type { AuthorizedTenant } from "./sdk-tenant-access.ts";

const helper = "conversation_topics";

export function createSdkTopicsRepository(client: WorkspaceSession, verifiedTenant?: AuthorizedTenant): TopicsRepository {
  const tenant = new Headers(client.transport.extra_headers).get(tenantHeader);
  let principal: string | undefined;

  async function withTenant<T>(signal: AbortSignal, run: (request: ReturnType<typeof coreSession>) => Promise<T>) {
    signal.throwIfAborted();
    const authorization = new Headers(await client.auth.headers()).get("authorization");
    signal.throwIfAborted();
    const token = /^Bearer (\S+)$/i.exec(authorization ?? "")?.[1];
    const grants = tokenGrants(token);
    if (!token && !isLocalSession(client) || new Headers(client.transport.extra_headers).get(tenantHeader) !== tenant ||
        (verifiedTenant ? verifiedTenant.tenant !== tenant || verifiedTenant.role !== "admin" : grants && !isTenantAdminScope(grants))) {
      throw new TopicsAccessError();
    }
    const headers = new Headers(token ? { Authorization: `Bearer ${token}` } : {});
    if (tenant) headers.set(tenantHeader, tenant);
    const request = coreSession(client.endpoint, headers, client.transport.timeout, signal, async req => {
      const response = await fetch(req.url, {
        method: req.method, headers: req.headers, body: req.body ? await req.text() : undefined,
        signal: req.signal, cache: "no-store", redirect: "error",
      });
      if ([401, 403].includes(response.status)) throw new TopicsAccessError();
      if (!response.ok) throw new TopicsRequestError(response, await response.json().catch(() => null));
      return response;
    });
    const identity = parseTenantSettingsResponse((await getSettingsApiV1SettingsGet(request())).data);
    const user = identity.user_id ?? (token ? principalId(token, client.auth.principalProvider) : undefined);
    const current = JSON.stringify([identity.tenant_name, user]);
    if (!identity.tenant_name || !user || (tenant && tenant !== identity.tenant_name) || (principal && principal !== current)) {
      throw new TopicsAccessError();
    }
    principal = current;
    signal.throwIfAborted();
    const result = await run(request);
    signal.throwIfAborted();
    return result;
  }

  return {
    read: signal => withTenant(signal, async request => parseConversationTopicOverview((await getTopicsApiV1ConversationTopicsGet(request())).data)),
    saveSettings: (settings, signal) => withTenant(signal, async request => {
      await updateSettingsApiV1ConversationTopicsSettingsPut({ ...request(), body: settings });
    }),
    saveTopic: (id, topic, signal) => withTenant(signal, async request => {
      if (id === reservedTopicId) throw new TopicsAccessError();
      if (id) await updateTopicApiV1ConversationTopicsCatalogTopicIdPut({ ...request(), path: { topic_id: id }, body: topic });
      else await createTopicApiV1ConversationTopicsCatalogPost({ ...request(), body: topic });
    }),
    readModel: signal => withTenant(signal, async request => {
      const [config, catalog] = await Promise.all([
        getLlmConfigurationsApiV1LlmConfigGet(request()).then(result => parseLlmAdminConfigurationList(result.data)),
        getLlmModelOptionsApiV1LlmConfigModelOptionsGet(request()).then(result => parseLlmAdminModelOptions(result.data)),
      ]);
      if (!Object.hasOwn(config.helper_models, helper)) throw new Error("The tagging model is unavailable.");
      const saved = config.helper_models[helper] ?? null;
      const available = new Set(config.available_chat_models);
      const options = new Map<string, TaggingModel["options"][number]>();
      for (const model of [...catalog.byo_credential_models, ...catalog.agentflow_catalog_models]) {
        if (model.id === saved || (available.has(model.id) && model.supports_json_schema_response_format)) {
          options.set(model.id, { id: model.id, name: model.name, provider: model.provider ?? undefined });
        }
      }
      if (saved && !options.has(saved)) options.set(saved, { id: saved, name: saved });
      return { saved, options: [...options.values()].sort((left, right) => left.name.localeCompare(right.name)) };
    }),
    saveModel: (model, expected, signal) => withTenant(signal, async request => {
      const config = parseLlmAdminConfigurationList((await getLlmConfigurationsApiV1LlmConfigGet(request())).data);
      if (!Object.hasOwn(config.helper_models, helper)) throw new Error("The tagging model is unavailable.");
      const actual = config.helper_models[helper] ?? null;
      if (actual !== expected) throw new TaggingModelConflict(actual);
      const saved = await setLlmHelperModelsApiV1LlmConfigHelperModelsPut({ ...request(), body: { helper_models: { ...config.helper_models, [helper]: model } } });
      parseLlmAdminConfigurationList(saved.data);
    }),
  };
}
