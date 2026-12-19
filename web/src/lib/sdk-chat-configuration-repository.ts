import { hasSessionAuthorization } from "./local-session.ts";
import { toRaw } from 'vue';
import { parseEffectiveConfig } from "./responses/resources/admin_scopes.ts";
import {
  getSettingsApiV1SettingsGet, updateSettingsApiV1SettingsPatch, listAgentsApiV1AgentsGet,
  updateAgentApiV1AgentsAgentIdPatch, listScopeProvidersApiV1AdminScopesProvidersGet,
  postEffectiveConfigApiV1AdminScopesEffectiveConfigPost, getLlmConfigurationsApiV1LlmConfigGet,
  listAvailableModelsApiV1ModelsGet, setLlmHelperModelsApiV1LlmConfigHelperModelsPut,
} from '@es-agentflow/sdk';
import { coreSession, type WorkspaceSession } from './core-session.ts';
import { readResponseError } from './read-recovery.ts';
import { scopeSelectionHeaders } from './scoped-sdk.ts';
import { validateContext, type WorkspaceContext } from './workspace-scope.ts';
import {
  ChatConfigurationError, chatChangeMatches, chatHelperAssignments, chatHelpers, chatHierarchySettings, chatObject,
  chatPreferencePatch, parseChatPreferences, priorChatChange,
  type ChatConfigurationChange, type ChatConfigurationRepository, type ChatConfigurationSnapshot, type ChatHelperSettings,
} from './chat-configuration.ts';

const pendingBySession = new WeakMap<WorkspaceSession, Map<string, ChatConfigurationChange>>();
let serial = 0;
const status = (error: unknown) => error instanceof Error && 'status' in error && typeof error.status === 'number' ? error.status : undefined;
const accessDenied = (error: unknown) => [401, 403].includes(status(error) ?? 0);
const deniedRead = () => new ChatConfigurationError('session', 'The signed-in tenant or user could not be verified.');
const deniedWrite = () => new ChatConfigurationError('denied', 'You don’t have permission to save this change.');
const uncertainWrite = () => new ChatConfigurationError('uncertain', 'The save could not be confirmed. Check the saved state before making another change.');
const conflict = () => new ChatConfigurationError('conflict', 'These settings changed since you opened them. Reload the current values before saving.');
const identifier = (value: unknown): value is string => typeof value === 'string' && !!value && value.trim() === value;

type Options = { client: WorkspaceSession; session?: WorkspaceSession; context?: WorkspaceContext; member?: boolean; fetch?: typeof fetch };
export function createSdkChatConfigurationRepository(options: Options): ChatConfigurationRepository {
  const session = options.session ?? options.client;
  const pending = pendingBySession.get(session) ?? new Map<string, ChatConfigurationChange>();
  pendingBySession.set(session, pending);
  const context = options.context ? {
    provider: structuredClone(toRaw(options.context.provider)),
    path: options.context.path ? structuredClone(toRaw(options.context.path)) : null,
  } : null;
  const path = context?.path ? validateContext(context.provider, context.path) : null;
  const selectedTenant = new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant');
  let live = true;
  let owner: string | undefined;

  function active(signal: AbortSignal) {
    signal.throwIfAborted();
    if (!live) throw new Error('The Chat Configuration workspace changed.');
  }

  async function capture(signal: AbortSignal) {
    active(signal);
    const auth = new Headers(await options.client.auth.headers());
    active(signal);
    if (!hasSessionAuthorization(options.client, auth)) throw deniedRead();
    const headers = new Headers(options.client.transport.extra_headers);
    if (headers.get('x-agentflow-tenant') !== selectedTenant) throw deniedRead();
    let rawSettings: unknown;
    let rawHelpers: unknown;
    let onDispatch: (() => void) | undefined;
    let rejected = false;
    const fetcher: typeof fetch = async (input, init) => {
      active(signal);
      const request = new URL(input instanceof Request ? input.url : String(input));
      const method = (init?.method ?? 'GET').toUpperCase();
      const write = method === 'PATCH' || method === 'PUT';
      if (write) {
        if (!onDispatch) throw deniedWrite();
        onDispatch();
      }
      const response = await (options.fetch ?? fetch)(input, { ...init, cache: 'no-store' });
      if (write && response.status >= 400 && response.status < 500 && ![408, 429].includes(response.status)) rejected = true;
      if (method === 'GET' && response.ok) {
        if (request.pathname.endsWith('/api/v1/settings')) rawSettings = await response.clone().json();
        if (request.pathname.endsWith('/api/v1/llm/config')) rawHelpers = await response.clone().json();
      }
      active(signal);
      return response;
    };
    function request(selected: typeof path) {
      const fixed = new Headers(headers);
      for (const key of [...fixed.keys()]) if (key.startsWith('x-agentflow-scope-')) fixed.delete(key);
      Object.entries(scopeSelectionHeaders(selected)).forEach(([key,value]) => fixed.set(key,value));
      auth.forEach((value,key) => fixed.set(key,value));
      return coreSession(options.client.endpoint, fixed, options.client.transport.timeout, signal, async req => {
        const response = await fetcher(req.url, {method:req.method, headers:req.headers, signal:req.signal, body:req.body ? await req.text() : undefined});
        if (!response.ok) throw readResponseError('Chat configuration request failed.', response);
        return response;
      });
    }
    const sdk = request(null);
    return {
      sdk, scoped: path ? request(path) : sdk,
      settings: () => chatObject(rawSettings), helpers: () => chatObject(rawHelpers),
      dispatch(callback: () => void) { onDispatch = callback; },
      get rejected() { return rejected; },
    };
  }

  type Operation = Awaited<ReturnType<typeof capture>>;
  async function readSnapshot(op: Operation, signal: AbortSignal): Promise<ChatConfigurationSnapshot> {
    try { await getSettingsApiV1SettingsGet(op.sdk()); }
    catch (error) { if (accessDenied(error)) throw deniedRead(); throw error; }
    const raw = op.settings();
    const tenant = raw?.tenant_name, user = raw?.user_id;
    if (!identifier(tenant) || !(user === null || identifier(user)) || selectedTenant !== null && tenant !== selectedTenant) throw deniedRead();
    const preferenceOwner = user === null ? 'tenant' : 'personal';
    const verified = JSON.stringify([tenant, preferenceOwner, user]);
    if (owner !== undefined && owner !== verified) throw deniedRead();
    const preferences = parseChatPreferences(raw?.settings);
    owner = verified;
    const listAgents = (request: Operation['sdk']) => listAgentsApiV1AgentsGet(request()).then(({data}) => data);
    let sharedUnscopedAgents: ReturnType<typeof listAgents> | null = null;
    const unscopedAgents = () => sharedUnscopedAgents ??= listAgents(op.sdk);
    const readAgents = async () => (await (preferenceOwner === 'tenant' || !path ? unscopedAgents() : listAgents(op.scoped)))
      .filter(agent => agent.can_be_chat_root === true && identifier(agent.id))
      .map(agent => ({ id: agent.id, label: agent.display_name || agent.name }));
    const readIdentity = async () => {
      const agents = (await unscopedAgents()).map(agent=>({...agent,override_display_name:agent.display_name_override}));
      const main = agents.filter(agent => agent.name === 'MainAgent');
      return main.length === 1 && /^[\w.-]+$/.test(main[0].id) && !['.', '..'].includes(main[0].id) && identifier(main[0].default_display_name) ? main[0] : null;
    };
    const readHierarchy = async () => path && context ? chatHierarchySettings(context, parseEffectiveConfig((await postEffectiveConfigApiV1AdminScopesEffectiveConfigPost({...op.sdk(), body:{provider_id: path.provider_id, path:path.path}})).data)) : null;
    let admin = false;
    const readHelpers = async (): Promise<ChatConfigurationSnapshot['helpers']> => {
      if (options.member) return 'denied';
      try {
        const [configResult, catalogResult] = await Promise.allSettled([
          getLlmConfigurationsApiV1LlmConfigGet(op.sdk()).then(({data})=>data),
          listAvailableModelsApiV1ModelsGet(op.sdk()).then(({data})=>data),
        ]);
        if (configResult.status === 'rejected') throw configResult.reason;
        const config = configResult.value;
        admin = true;
        const raw = op.helpers();
        const assignments = chatObject(raw?.helper_models ?? raw?.helperModels);
        if (!assignments || !Object.values(assignments).every(value => value === null || identifier(value))) return 'unavailable';
        const resolvedMap = chatObject(raw?.resolved_helper_models ?? raw?.resolvedHelperModels);
        if (catalogResult.status === 'rejected') throw catalogResult.reason;
        const catalog = catalogResult.value;
        const effective: ChatHelperSettings['resolved'] = {};
        for (const { key } of chatHelpers) {
          const resolved = resolvedMap?.[key];
          const matches = catalog.filter(model => {
            const helpers = model.assignedHelpers ?? chatObject(model)?.assigned_helpers;
            return Array.isArray(helpers) && helpers.includes(key);
          });
          if (resolved === null || identifier(resolved)) effective[key] = resolved;
          else if (assignments[key] === null) effective[key] = null;
          else if (matches.length === 1) effective[key] = matches[0].id;
        }
        return {
          assignments: config.helper_models, resolved: effective,
          models: catalog.map(model => ({ id: model.id, label: model.name || model.id, provider: model.provider || undefined,
            selectable: config.available_chat_models.includes(model.id) && model.available && (model.providerAccessible ?? chatObject(model)?.provider_accessible) !== false,
            json: (model.capabilities.supportsJsonObjectResponseFormat ?? chatObject(model.capabilities)?.supports_json_object_response_format) === true })),
        };
      } catch (error) { return accessDenied(error) ? 'denied' : 'unavailable'; }
    };
    const [agents, identity, helpers, hierarchy] = await Promise.all([
      options.member ? null : readAgents().catch(() => null), options.member ? null : readIdentity().catch(() => null),
      readHelpers(), readHierarchy().catch(() => 'unavailable' as const),
    ]);
    if (!options.member && !admin && (preferenceOwner === 'tenant' || identity)) {
      // Shared settings still work on installations where the model configuration endpoint is unavailable.
      admin = await listScopeProvidersApiV1AdminScopesProvidersGet(op.sdk()).then(() => true, () => false);
    }
    active(signal);
    return { owner: verified, tenant, preferences, preferenceOwner, canSetPreferences: preferenceOwner === 'personal' || admin,
      agents, identity, canSetIdentity: admin, helpers, hierarchy };
  }

  function requireOwner(before: ChatConfigurationSnapshot, fresh: ChatConfigurationSnapshot) {
    if (before.owner !== fresh.owner) throw deniedWrite();
  }

  async function submit(op: Operation, fresh: ChatConfigurationSnapshot, change: ChatConfigurationChange) {
    if (change.area === 'preferences') {
      if (!fresh.canSetPreferences) throw deniedWrite();
      if (fresh.preferenceOwner === 'tenant' && ('autocomplete' in change.values || 'background' in change.values)) throw deniedWrite();
      if (typeof change.values.agentId === 'string' && !fresh.agents?.some(agent => agent.id === change.values.agentId)) throw conflict();
      const patch = chatPreferencePatch(change.values);
      const settings = Object.fromEntries(Object.entries(patch).map(([section, fields]) => [
        section, Object.fromEntries(Object.entries(fields).map(([key, value]) => [
          key.replace(/_([a-z])/g, (_, letter: string) => letter.toUpperCase()), value,
        ])),
      ]));
      await updateSettingsApiV1SettingsPatch({...op.sdk(), body:{settings}});
    } else if (change.area === 'identity') {
      if (!fresh.canSetIdentity || fresh.identity?.id !== change.id) throw deniedWrite();
      if (change.value !== null && (!identifier(change.value) || change.value.length > 255)) throw conflict();
      await updateAgentApiV1AgentsAgentIdPatch({...op.sdk(), path:{agent_id:change.id}, body:{display_name_override:change.value}});
    } else {
      const helpers = fresh.helpers;
      if (typeof helpers !== 'object') throw deniedWrite();
      if (!chatHelpers.some(helper => helper.key === change.key)) throw deniedWrite();
      if (typeof change.value === 'string' && !helpers.models.some(model => model.id === change.value && model.selectable && (change.key !== 'follow_up_suggestions' || model.json))) throw conflict();
      await setLlmHelperModelsApiV1LlmConfigHelperModelsPut({...op.sdk(),body:{helper_models:chatHelperAssignments(helpers, change.key, change.value)}});
    }
  }

  const read = async (signal: AbortSignal) => readSnapshot(await capture(signal), signal);
  return {
    key: `chat-configuration-sdk-${++serial}`,
    read,
    pending(key) { return key === owner ? pending.get(key) : undefined; },
    async save(before, change, signal) {
      const op = await capture(signal);
      const fresh = await readSnapshot(op, signal);
      requireOwner(before, fresh);
      if (pending.has(fresh.owner)) throw uncertainWrite();
      if (change.area === 'helpers' && fresh.helpers === 'denied') throw deniedWrite();
      const prior = priorChatChange(before, change);
      if (!prior || !chatChangeMatches(fresh, prior)) throw conflict();
      let dispatched = false;
      op.dispatch(() => {
        if (dispatched || pending.has(fresh.owner)) throw uncertainWrite();
        pending.set(fresh.owner, change);
        dispatched = true;
      });
      try {
        await submit(op, fresh, change);
        const confirmed = await readSnapshot(op, signal);
        if (!chatChangeMatches(confirmed, change)) throw uncertainWrite();
        pending.delete(fresh.owner);
        return confirmed;
      } catch (error) {
        if (dispatched && !op.rejected) throw uncertainWrite();
        if (dispatched) pending.delete(fresh.owner);
        if (accessDenied(error)) throw deniedWrite();
        throw error;
      }
    },
    async confirm(before, signal) {
      const change = pending.get(before.owner);
      if (!change) throw uncertainWrite();
      const snapshot = await read(signal);
      requireOwner(before, snapshot);
      if (change.area === 'identity' && snapshot.identity?.id !== change.id || change.area === 'helpers' && typeof snapshot.helpers !== 'object') throw uncertainWrite();
      const saved = chatChangeMatches(snapshot, change);
      pending.delete(before.owner);
      return { snapshot, saved };
    },
    retire() { live = false; },
  };
}
