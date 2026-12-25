import { parseLlmAdminModelOptions, parseLLMKeyTestResult } from "./responses/models.ts";
import { retryRead, readResponseError } from './read-recovery.ts';
import {
 getSettingsApiV1SettingsGet, getLlmConfigurationsApiV1LlmConfigGet, getLlmModelOptionsApiV1LlmConfigModelOptionsGet,
 saveLlmConfigurationApiV1LlmConfigPost, deleteLlmConfigurationApiV1LlmConfigConfigUuidDelete,
 setLlmKeyModeApiV1LlmConfigModePut, setLlmModelAvailabilityApiV1LlmConfigAvailabilityPut,
 setLlmEmbeddingModelAvailabilityApiV1LlmConfigEmbeddingAvailabilityPut, testApiKeyApiV1LlmConfigTestKeyPost,
 discoverLlmModelOptionsApiV1LlmConfigModelOptionsDiscoverPost,
} from '@es-agentflow/sdk';
import { coreSession, type WorkspaceSession } from './core-session.ts';
import type { LLMConfigurationSaveOptions, LLMModelAvailabilityOptions, LLMKeyTestOptions, LLMModelDiscoveryOptions } from "./responses/resources/models.ts";
import type { ModelAccessRepository } from './model-access-repository.ts';
import { ModelAccessReadError, ModelAccessWriteError } from './model-access-repository.ts';
import { parseModelAccessCatalog, parseModelAccessConfiguration, parseModelAccessProvider } from './model-access.ts';
import type { ModelAccessCatalog, ModelAccessHost, ModelAccessConfiguration } from './model-access.ts';
import type { SessionAuthorityCache } from './session-authority-cache.ts';
import { createWarmFlight } from './in-flight-warmup.ts';

interface Options { client: WorkspaceSession; fetch?: typeof fetch; tenantId?: string; authorityCache?: SessionAuthorityCache }
interface LiveRepository extends ModelAccessRepository { subscribeHost(listener: (host: ModelAccessHost) => void): () => void }
type Json = Record<string, unknown>;
const record = (value: unknown): value is Json => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const text = (value: unknown): value is string => typeof value === 'string' && Boolean(value.trim()) && value === value.trim();
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string');
let instances = 0;

function credentials(input:LLMKeyTestOptions | LLMConfigurationSaveOptions) {
  return {
    provider:input.provider, api_key:input.api_key??undefined, auth_mode:input.auth_mode??undefined, aws_region:input.aws_region??undefined,
    aws_access_key_id:input.aws_access_key_id??undefined, aws_secret_access_key:input.aws_secret_access_key??undefined,
    aws_session_token:input.aws_session_token??undefined,
  };
}
function providerFields(input:LLMConfigurationSaveOptions | LLMModelDiscoveryOptions) {
  return {...credentials(input), allowed_models:input.allowed_models ? [...input.allowed_models] : undefined, model_preferences:input.model_preferences??undefined,
    pricing_authorization:input.pricing_authorization??undefined};
}
function rawConfiguration(value: unknown) {
  if (!record(value) || !record(value.helper_models) || !Object.values(value.helper_models).every(item => item === null || typeof item === 'string')) throw new Error('Invalid model configuration.');
  return parseModelAccessConfiguration(value);
}
function rawCatalog(value: unknown) {
  const parsed = parseModelAccessCatalog(value);
  if (![...parsed.agentflow_catalog_models, ...parsed.byo_credential_models].every(item => typeof item.available === 'boolean' && typeof item.supports_vision === 'boolean' && typeof item.supports_tools === 'boolean' && ['rate_card', 'provider_receipt', 'unavailable'].includes(item.pricing_mode) && (item.provider_accessible === undefined || [true, false, null].includes(item.provider_accessible)))) throw new Error('Invalid model catalog.');
  return parsed;
}
function safeCatalog(value: unknown) {
  const parsed = rawCatalog(parseLlmAdminModelOptions(value));
  const keys = ['id', 'provider', 'name', 'category', 'catalog_source', 'supports_vision', 'supports_tools', 'cost_per_1k_tokens', 'cost_per_1k_tokens_exact', 'long_context_token_threshold', 'long_context_cost_per_1k_tokens', 'long_context_cost_per_1k_tokens_exact', 'context_window', 'max_tokens', 'supported_reasoning_efforts', 'pricing_mode', 'available', 'availability_reason', 'provider_accessible', 'provider_access_reason', 'rate_card_id', 'rate_card_source', 'rate_card_source_version', 'rate_card_effective_from', 'rate_card_entries', 'reasoning'];
  const project = (items: typeof parsed.agentflow_catalog_models) => items.map(item => Object.fromEntries(keys.filter(key => key in item).map(key => [key, structuredClone(item[key])])) as typeof item);
  return { agentflow_catalog_models: project(parsed.agentflow_catalog_models), byo_credential_models: project(parsed.byo_credential_models) };
}
export function createSdkModelAccessRepository(options: Options): LiveRepository {
  const instance = ++instances, listeners = new Set<(host: ModelAccessHost) => void>();
  let acceptedIdentity: string | null = null, observedIdentity: string | null = null, epoch = 0, cacheVersion = 0;
  let operationSequence = 0, lastObservation = 0, alive = true;
  let currentHost: ModelAccessHost | null = null;
  let cachedConfig: { identity: string; epoch: number; cacheVersion: number; value: ModelAccessConfiguration } | null = null;
  let cachedCatalog: { identity: string; epoch: number; cacheVersion: number; value: ModelAccessCatalog } | null = null;
  const warmFlight = createWarmFlight<{ host: ModelAccessHost; config?: ModelAccessConfiguration; catalog?: ModelAccessCatalog; readError?: unknown }>();
  function clearCaches() { cacheVersion++; cachedConfig = null; cachedCatalog = null; }
  function publish(tenantId: string, identity: string, allowed: boolean): ModelAccessHost {
    if (observedIdentity !== identity) { observedIdentity = identity; epoch++; clearCaches(); }
    if (!allowed) clearCaches();
    const previous = currentHost;
    const host: ModelAccessHost = { tenantId, clientEpoch: `model-sdk-${instance}-${epoch}`, state: 'ready', canManageTenant: allowed,
      capabilities: { source: true, save: true, remove: true, availability: true, embedding: true, test: true, discovery: true } };
    currentHost = host;
    if (!previous || JSON.stringify(previous) !== JSON.stringify(host)) {
      clearCaches();
      for (const listener of listeners) listener(structuredClone(host));
    }
    return structuredClone(host);
  }
  function revoke(sequence: number) {
    if (sequence < lastObservation) return;
    lastObservation = sequence;
    warmFlight.cancel();
    clearCaches();
    if (currentHost && observedIdentity) publish(currentHost.tenantId, observedIdentity, false);
  }
  async function operation(signal: AbortSignal, targetIdentity?: string | null, allowAuthorityCache = false) {
    const sequence = ++operationSequence;
    signal.throwIfAborted();
    if (!alive) throw new ModelAccessReadError('denied');
    const authHeaders = { ...await options.client.auth.headers() };
    signal.throwIfAborted();
    if (!alive) throw new ModelAccessReadError('denied');
    const extraHeaders = Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key]) => !key.toLowerCase().startsWith('x-agentflow-scope-')));
    const tracking = { attempted: false, acknowledged: false, rejected: false, denied: false, configDenied: false, authorizing: false, configuration: null as ModelAccessConfiguration | null };
    const transportFetch = options.authorityCache ? options.authorityCache.wrapFetch(options.fetch ?? fetch, () => allowAuthorityCache) : (options.fetch ?? fetch);
    const headers = new Headers(extraHeaders);
    for (const [name, value] of Object.entries(authHeaders)) headers.set(name, value);
    const request = coreSession(options.client.endpoint, headers, options.client.transport.timeout, signal, async req => {
        signal.throwIfAborted();
        const path = new URL(req.url).pathname, method = req.method;
        const mutation = ['PUT', 'DELETE'].includes(method) || method === 'POST' && path.endsWith('/llm/config');
        if (mutation && (targetIdentity === undefined || targetIdentity === null || targetIdentity !== acceptedIdentity || targetIdentity !== observedIdentity)) throw new ModelAccessWriteError('rejected');
        if (mutation) tracking.attempted = true;
        const response = await transportFetch(req.url, { method, headers:req.headers, signal:req.signal, body:req.body ? await req.text() : undefined });
        signal.throwIfAborted();
        if (response.status === 401 || response.status === 403) {
          if (tracking.authorizing && method === 'GET' && path.endsWith('/llm/config')) {
            tracking.configDenied = true;
          } else {
            tracking.denied = true;
            revoke(sequence);
          }
        }
        if (mutation) {
          if (response.ok) tracking.acknowledged = true;
          else if (response.status >= 400 && response.status < 500 && response.status !== 408) tracking.rejected = true;
        }
        if (response.ok) {
          const value: unknown = await response.clone().json();
          if (path.endsWith('/llm/config') && method === 'GET' || path.endsWith('/availability') || path.endsWith('/embedding-availability')) tracking.configuration = rawConfiguration(value);
          else if (path.endsWith('/model-options') || path.endsWith('/model-options/discover')) rawCatalog(value);
          else if (path.endsWith('/llm/config') && method === 'POST') parseModelAccessProvider(value);
          else if (path.endsWith('/mode') && (!record(value) || !['platform', 'byo'].includes(String(value.mode)))) throw new Error('Invalid source acknowledgement.');
          else if (method === 'DELETE' && (!record(value) || typeof value.success !== 'boolean')) throw new Error('Invalid removal acknowledgement.');
          else if (path.endsWith('/test-key') && (!record(value) || typeof value.valid !== 'boolean' || !strings(value.tested_models) || !(value.error === null || typeof value.error === 'string'))) throw new Error('Invalid test result.');
          else if (path.endsWith('/settings') && (!record(value) || !text(value.user_id) || !text(value.tenant_name) || !record(value.settings))) throw new Error('Invalid model identity.');
        }
        if (!response.ok) throw readResponseError('Model access request failed.', response);
        return response;
      });
    async function authorize() {
      tracking.authorizing = true;
      tracking.configDenied = false;
      const [settingsResult, configResult] = await Promise.allSettled([
        getSettingsApiV1SettingsGet(request()).then(result => result.data),
        getLlmConfigurationsApiV1LlmConfigGet(request()),
      ]);
      tracking.authorizing = false;
      if (settingsResult.status === 'rejected') throw settingsResult.reason;
      const settings = settingsResult.value;
      if (!text(settings.tenant_name) || !text(settings.user_id)) throw new ModelAccessReadError('unavailable');
      if (options.tenantId && settings.tenant_name !== options.tenantId) { revoke(sequence); throw new ModelAccessReadError('denied'); }
      const identity = JSON.stringify([settings.tenant_name, settings.user_id]);
      let allowed = true;
      if (configResult.status === 'rejected') {
        if (!tracking.configDenied && !tracking.denied) throw configResult.reason;
        allowed = false;
      }
      signal.throwIfAborted();
      if (sequence < lastObservation && (identity !== observedIdentity || allowed !== currentHost?.canManageTenant)) throw new ModelAccessReadError('unavailable');
      lastObservation = Math.max(lastObservation, sequence);
      const host = publish(settings.tenant_name, identity, allowed);
      return { identity, host };
    }
    return { request, tracking, authorize };
  }
  async function read<T>(signal: AbortSignal, action: (op: Awaited<ReturnType<typeof operation>>) => Promise<T>, allowAuthorityCache = false) {
    try { return await action(await operation(signal, undefined, allowAuthorityCache)); }
    catch (error) { if (signal.aborted) throw error; throw new ModelAccessReadError(error instanceof ModelAccessReadError && error.reason === 'denied' || currentHost?.canManageTenant === false ? 'denied' : 'unavailable'); }
  }
  async function write<T>(signal: AbortSignal, action: (op: Awaited<ReturnType<typeof operation>>) => Promise<T>): Promise<T> {
    warmFlight.cancel();
    clearCaches();
    const targetIdentity = acceptedIdentity;
    let op: Awaited<ReturnType<typeof operation>> | null = null;
    try {
      op = await operation(signal, targetIdentity);
      const verified = await op.authorize();
      if (!verified.host.canManageTenant || targetIdentity === null || verified.identity !== targetIdentity || acceptedIdentity !== targetIdentity) throw new ModelAccessWriteError('rejected');
      return await action(op);
    } catch {
      throw new ModelAccessWriteError(!op || !op.tracking.attempted || op.tracking.rejected && !op.tracking.acknowledged ? 'rejected' : 'unconfirmed');
    } finally {
      clearCaches();
    }
  }
  async function authorized(op: Awaited<ReturnType<typeof operation>>) {
    const targetIdentity = acceptedIdentity;
    const verified = await op.authorize();
    if (!verified.host.canManageTenant || targetIdentity !== verified.identity || acceptedIdentity !== targetIdentity) throw new ModelAccessReadError('denied');
    return verified;
  }
  function executeHostAndSnapshot(signal: AbortSignal) {
    return read(signal, async op => {
      const verified = await op.authorize();
      acceptedIdentity = verified.identity;
      if (verified.host.state !== 'ready') return { host: verified.host };
      if (!verified.host.canManageTenant) return { host: verified.host, readError: new ModelAccessReadError('denied') };
      const startedEpoch = epoch, startedCacheVersion = cacheVersion;
      try {
        const config = parseModelAccessConfiguration(op.tracking.configuration);
        const catalog = safeCatalog(await retryRead(() => getLlmModelOptionsApiV1LlmConfigModelOptionsGet(op.request()).then(result => result.data), signal));
        signal.throwIfAborted();
        if (acceptedIdentity !== verified.identity || observedIdentity !== verified.identity || epoch !== startedEpoch || !currentHost?.canManageTenant) {
          return { host: currentHost ? structuredClone(currentHost) : verified.host, readError: new ModelAccessReadError('denied') };
        }
        if (cacheVersion === startedCacheVersion) {
          cachedConfig = { identity: verified.identity, epoch: startedEpoch, cacheVersion: startedCacheVersion, value: structuredClone(config) };
          cachedCatalog = { identity: verified.identity, epoch: startedEpoch, cacheVersion: startedCacheVersion, value: structuredClone(catalog) };
        }
        return { host: verified.host, config, catalog };
      } catch (error) {
        if (signal.aborted) throw error;
        const readError = error instanceof ModelAccessReadError ? error : new ModelAccessReadError(currentHost?.canManageTenant === false ? 'denied' : 'unavailable');
        return { host: currentHost && observedIdentity === verified.identity ? structuredClone(currentHost) : verified.host, readError };
      }
    }, true);
  }
  return {
    mode: 'live',
    embeddingPolicy: 'tenant-selection',
    subscribeHost(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    cachedHost() {
      if (!alive || !acceptedIdentity || acceptedIdentity !== observedIdentity || currentHost?.state !== 'ready') return null;
      return structuredClone(currentHost);
    },
    cachedSnapshot() {
      if (!alive || !acceptedIdentity || acceptedIdentity !== observedIdentity || currentHost?.state !== 'ready' || !currentHost.canManageTenant || !cachedConfig || !cachedCatalog || cachedConfig.identity !== acceptedIdentity || cachedConfig.epoch !== epoch || cachedConfig.cacheVersion !== cacheVersion || cachedCatalog.identity !== acceptedIdentity || cachedCatalog.epoch !== epoch || cachedCatalog.cacheVersion !== cacheVersion) return null;
      return structuredClone({ config: cachedConfig.value, catalog: cachedCatalog.value });
    },
    host(signal) { warmFlight.cancel(); return read(signal, async op => { const verified = await op.authorize(); acceptedIdentity = verified.identity; return verified.host; }, false); },
    hostAndSnapshot(signal) {
      const adopted = warmFlight.adopt(signal);
      if (adopted) return adopted;
      return executeHostAndSnapshot(signal);
    },
    warmUp() {
      if (!alive) return;
      if (currentHost?.state === 'ready' && (currentHost.canManageTenant === false || (currentHost.canManageTenant && cachedConfig && cachedCatalog))) return;
      warmFlight.start(s => executeHostAndSnapshot(s));
    },
    retire() {
      alive = false;
      warmFlight.cancel();
      clearCaches();
      listeners.clear();
    },
    readConfigurations(signal) {
      return read(signal, async op => {
        const verified = await authorized(op);
        const startedEpoch = epoch, startedCacheVersion = cacheVersion;
        const config = parseModelAccessConfiguration(op.tracking.configuration);
        if (acceptedIdentity === verified.identity && observedIdentity === verified.identity && epoch === startedEpoch && cacheVersion === startedCacheVersion && currentHost?.canManageTenant) {
          cachedConfig = { identity: verified.identity, epoch: startedEpoch, cacheVersion: startedCacheVersion, value: structuredClone(config) };
        }
        return config;
      });
    },
    readModelOptions(signal, settings) {
      return read(signal, async op => {
        const verified = await authorized(op);
        const startedEpoch = epoch, startedCacheVersion = cacheVersion;
        const catalog = safeCatalog(await getLlmModelOptionsApiV1LlmConfigModelOptionsGet({...op.request(),query:settings?.refresh ? {refresh:true} : undefined}).then(result => result.data));
        if (acceptedIdentity === verified.identity && observedIdentity === verified.identity && epoch === startedEpoch && cacheVersion === startedCacheVersion && currentHost?.canManageTenant) {
          cachedCatalog = { identity: verified.identity, epoch: startedEpoch, cacheVersion: startedCacheVersion, value: structuredClone(catalog) };
        }
        return catalog;
      });
    },
    saveProvider(input: LLMConfigurationSaveOptions, signal) { return write(signal, async op => {
      const saved = parseModelAccessProvider((await saveLlmConfigurationApiV1LlmConfigPost({...op.request(),body:providerFields(input)})).data);
      if (saved.provider !== input.provider) throw new Error('Invalid provider acknowledgement.');
      return { ...saved, model_preferences: null };
    }); },
    removeProvider(uuid, signal) { return write(signal, op => deleteLlmConfigurationApiV1LlmConfigConfigUuidDelete({...op.request(),path:{config_uuid:uuid}}).then(result=>record(result.data) && result.data.success===true)); },
    setSource(mode, signal) { return write(signal, async op => { await setLlmKeyModeApiV1LlmConfigModePut({...op.request(),body:{mode}}); await getLlmConfigurationsApiV1LlmConfigGet(op.request()); const saved=parseModelAccessConfiguration(op.tracking.configuration);if(saved.mode!==mode)throw Error('Model source was not confirmed.');return saved; }); },
    setAvailability(input: LLMModelAvailabilityOptions, signal) { return write(signal, async op => parseModelAccessConfiguration((await setLlmModelAvailabilityApiV1LlmConfigAvailabilityPut({...op.request(),body:{disabled_providers:input.disabled_providers,enabled_models:input.enabled_models}})).data)); },
    readVision(signal) {
      return read(signal, async op => {
        // The PDF preview is available to workspace members, including those denied admin config.
        const {identity} = await op.authorize();
        if (acceptedIdentity !== null && acceptedIdentity !== identity) throw new ModelAccessReadError('denied');
        const request = op.request();
        const {data} = await request.client.get({...request,url:'/api/v1/llm/config/pdf-vision'});
        if (identity !== observedIdentity) throw new ModelAccessReadError('denied');
        if (!record(data) || !text(data.model) || !(data.automatic === null || text(data.automatic)) ||
            !Array.isArray(data.choices) || !data.choices.every(item=>record(item)&&text(item.id)&&text(item.name)&&text(item.provider))) throw new ModelAccessReadError('unavailable');
        return {model:data.model,automatic:data.automatic,choices:data.choices};
      });
    },
    saveVision(model,signal) {
      return write(signal, async op => {
        const request = op.request();
        const {data} = await request.client.put({...request,url:'/api/v1/llm/config/pdf-vision',headers:{'Content-Type':'application/json'},body:{model}});
        if(!record(data)||data.model!==model) throw new Error('PDF vision save was not confirmed.');
      });
    },
    setEmbedding(input, signal) { return write(signal, async op => parseModelAccessConfiguration((await setLlmEmbeddingModelAvailabilityApiV1LlmConfigEmbeddingAvailabilityPut({...op.request(),body:{enabled_embedding_models:input.enabled_embedding_models}})).data)); },
    testCredentials(input: LLMKeyTestOptions, signal) { return read(signal, async op => { await authorized(op); const value = parseLLMKeyTestResult((await testApiKeyApiV1LlmConfigTestKeyPost({...op.request(),body:{...credentials(input),models:input.models ? [...input.models] : undefined}})).data); return { valid: value.valid, error: value.valid ? null : 'Credentials could not be verified.', tested_models: [...value.tested_models] }; }); },
    discoverModels(input: LLMModelDiscoveryOptions, signal) { return read(signal, async op => { await authorized(op); return safeCatalog((await discoverLlmModelOptionsApiV1LlmConfigModelOptionsDiscoverPost({...op.request(),body:providerFields(input)})).data); }); },
  };
}
