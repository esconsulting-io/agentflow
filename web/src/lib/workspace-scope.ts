import type { coreSession } from './core-session.ts';
import type { ScopeOption, ScopePath, ScopeProvider } from "./responses/resources/admin_scopes.ts";
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import {
  getEffectiveConfigApiV1AdminScopesEffectiveConfigGet, getScopePathApiV1AdminScopesPathGet,
  listScopeOptionsApiV1AdminScopesOptionsGet, listScopeProvidersApiV1AdminScopesProvidersGet,
  postEffectiveConfigApiV1AdminScopesEffectiveConfigPost,
} from '@es-agentflow/sdk';
import { parseEffectiveConfig, parseScopeOptionList, parseScopePath, parseScopeProviderList } from "./responses/resources/admin_scopes.ts";
import {scopedCoreSession} from './scoped-core-session.ts';
import type {WorkspaceSession} from './core-session.ts';
import { validateScopePath } from "./scoped-sdk.ts";

import { principalId } from "./agents/grant.ts";
import { createSwrCache } from "./query-cache.ts";

export interface WorkspaceContext { provider: ScopeProvider; path: ScopePath | null; singleTenant?: boolean; localDevelopment?: boolean }
export interface ScopeDirectory {
  providers(signal: AbortSignal): Promise<ScopeProvider[]>;
  options(provider: ScopeProvider, index: number, parents: ScopeOption[], signal: AbortSignal): Promise<ScopeOption[]>;
  resolve(provider: ScopeProvider, target: ScopeRef | null, signal: AbortSignal): Promise<WorkspaceContext>;
  resolveConfigured?(providerId: string, target: ScopeRef | null, signal: AbortSignal, options?: { singleProvider?: boolean; onResolving?: () => void }): Promise<WorkspaceContext>;
  invalidate?(): void;
}
/** Said when the scope directory refuses the caller (403). Core gives scope administration to tenant admins only, so trying again cannot help. */
export const workspaceAccessDenied = "You need tenant admin access to manage agents here. Ask a tenant admin for access, then sign in again.";
/** Said when one workspace refuses the caller (403) although the directory answered: another workspace may still be theirs. */
export const workspaceRefused = "You don’t have access to this workspace. Choose another workspace, or ask a tenant admin for access.";
export async function loadConfiguredScopeProvider(directory: ScopeDirectory, signal: AbortSignal): Promise<ScopeProvider> {
  const providers = await directory.providers(signal);
  signal.throwIfAborted();
  if (providers.length !== 1) throw new Error("Expected one configured workspace hierarchy.");
  return providers[0];
}
export const usesPooledBudgets = (provider: Pick<ScopeProvider, "levels">) =>
  provider.levels.some(level => level.id === "hq" || level.id === "hq_pool") && provider.levels.some(level => level.id === "account");
export const sameRef = (a: ScopeRef, b: ScopeRef) => a.provider === b.provider && a.scope_type === b.scope_type && a.scope_id === b.scope_id;
export function contextLabel(context: WorkspaceContext): string {
  return context.path?.segments.map(segment => segment.display_name || segment.label).join(" / ") || "Tenant level";
}
export async function directScopeOptions(directory: ScopeDirectory, context: WorkspaceContext, signal: AbortSignal): Promise<ScopeOption[]> {
  const parents = context.path?.segments ?? [];
  if (!context.provider.levels[parents.length]) return [];
  const options = await directory.options(context.provider, parents.length, parents, signal);
  signal.throwIfAborted();
  return options.filter(option => !option.disabled);
}

export async function resolveDirectChild(directory: ScopeDirectory, context: WorkspaceContext, child: ScopeOption, signal: AbortSignal): Promise<WorkspaceContext> {
  const resolved = await directory.resolve(context.provider, child.ref, signal);
  const parents = context.path?.path ?? [];
  const path = resolved.path?.path;
  signal.throwIfAborted();
  if (!path || path.length !== parents.length + 1 || !sameRef(path[parents.length], child.ref) ||
      parents.some((parent, index) => !sameRef(parent, path[index]))) {
    throw new Error("The workspace is no longer a child of the selected scope.");
  }
  return resolved;
}
export function validateContext(provider: ScopeProvider, path: ScopePath): ScopePath {
  const accepted = validateScopePath(path, provider.provider_id);
  if (accepted.segments.length !== accepted.path.length || accepted.path.length > provider.levels.length ||
      accepted.segments.some((segment, index) => !sameRef(segment.ref, accepted.path[index]) ||
        segment.level_id !== provider.levels[index].id || segment.parent_level_id !== (provider.levels[index - 1]?.id ?? null) || segment.disabled || !segment.value ||
        (index === 0 ? segment.parent_ref !== null : !segment.parent_ref || !sameRef(segment.parent_ref, accepted.path[index - 1]) || segment.parent_value !== accepted.segments[index - 1].value))) {
    throw new Error("The selected workspace path could not be authorized.");
  }
  return accepted;
}
export function validateDraftPath(context: WorkspaceContext, choices: ScopeOption[]) {
  const path = context.path?.path ?? [];
  if (path.length !== choices.length || choices.some((choice, index) => !sameRef(choice.ref, path[index]))) {
    throw new Error("The selected workspace ancestry changed. Choose it again.");
  }
}
export async function readScopeSelection(request: ReturnType<typeof coreSession>, provider_id: string, target: ScopeRef | null) {
  if (!target) {
    const result = await postEffectiveConfigApiV1AdminScopesEffectiveConfigPost({...request(), body:{provider_id,path:[]}});
    return {rawPath:null, effective:parseEffectiveConfig(result.data)};
  }
  const query = {provider_id,scope_type:target.scope_type,scope_id:target.scope_id};
  const [path, config] = await Promise.allSettled([
    getScopePathApiV1AdminScopesPathGet({...request(),query}),
    getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...request(),query}),
  ]);
  if (path.status === 'rejected') throw path.reason;
  if (config.status === 'rejected') throw config.reason;
  return {rawPath:parseScopePath(path.value.data),effective:parseEffectiveConfig(config.value.data)};
}

export function createSdkScopeDirectory(client: WorkspaceSession, fetcher?: typeof fetch, options?: { cache?: boolean }): ScopeDirectory {
  const session = scopedCoreSession(client, null, fetcher);
  const useCache = options?.cache === true;
  const providersCache = useCache ? createSwrCache<ScopeProvider[]>({ ttlMs: 60_000, maxEntries: 4 }) : null;
  const optionsCache = useCache ? createSwrCache<ScopeOption[]>({ ttlMs: 60_000, maxEntries: 64 }) : null;
  function clearCaches() {
    providersCache?.clear();
    optionsCache?.clear();
  }
  async function cacheOwner(signal: AbortSignal): Promise<string | null> {
    const authHeaders = new Headers(await client.auth.headers());
    signal.throwIfAborted();
    const bearer = /^Bearer (\S+)$/i.exec(authHeaders.get("authorization") ?? "")?.[1];
    if (!bearer) {
      clearCaches();
      return null;
    }
    const principal = principalId(bearer, client.auth.principalProvider) ?? bearer;
    const tenant = new Headers(client.transport.extra_headers).get("x-agentflow-tenant") ?? "__default__";
    return JSON.stringify([tenant, principal]);
  }
  async function loadProviders(signal: AbortSignal) {
    try {
      const { providers } = parseScopeProviderList((await listScopeProvidersApiV1AdminScopesProvidersGet(session(signal)())).data);signal.throwIfAborted();
      if (new Set(providers.map(provider => provider.provider_id)).size !== providers.length || providers.some(provider =>
        !provider.provider_id || new Set(provider.levels.map(level => level.id)).size !== provider.levels.length ||
        provider.levels.some((level, index) => level.parent_level_id !== (provider.levels[index - 1]?.id ?? null)))) throw new Error("Invalid workspace directory.");
      return providers;
    } catch (error) {
      const status = (error as { status_code?: number } | null)?.status_code;
      if (status === 401 || status === 403) clearCaches();
      throw error;
    }
  }
  async function loadOptions(provider: ScopeProvider, index: number, parents: ScopeOption[], signal: AbortSignal) {
    const level = provider.levels[index], parent = parents.at(-1);
    if (!level || parents.length !== index) throw new Error("Invalid workspace parent.");
    try {
      const { items } = parseScopeOptionList((await listScopeOptionsApiV1AdminScopesOptionsGet({...session(signal)(),query:{ provider_id: provider.provider_id, level_id: level.id,
        ...(parent ? { parent_level_id: parent.level_id, parent_value: parent.value } : {}),
        ...Object.fromEntries(parents.map(option => [option.level_id.startsWith("selected_") ? option.level_id : "selected_"+option.level_id, option.value])),
      }})).data);
      signal.throwIfAborted();
      if (new Set(items.map(item => item.value)).size !== items.length || items.some(item => !item.value || item.level_id !== level.id || item.parent_level_id !== level.parent_level_id || item.ref.provider !== provider.provider_id || !item.ref.scope_type || !item.ref.scope_id ||
        (parent ? !item.parent_ref || !sameRef(item.parent_ref, parent.ref) || item.parent_value !== parent.value : item.parent_ref !== null))) throw new Error("Invalid workspace options.");
      return items;
    } catch (error) {
      const status = (error as { status_code?: number } | null)?.status_code;
      if (status === 401 || status === 403) clearCaches();
      throw error;
    }
  }
  return {
    invalidate: clearCaches,
    async providers(signal) {
      if (!providersCache) return loadProviders(signal);
      const owner = await cacheOwner(signal);
      if (!owner) return loadProviders(signal);
      providersCache.setOwner(owner);
      return providersCache.read("providers", signal, shared => loadProviders(shared));
    },
    async options(provider, index, parents, signal) {
      if (!optionsCache) return loadOptions(provider, index, parents, signal);
      const level = provider.levels[index];
      if (!level || parents.length !== index) throw new Error("Invalid workspace parent.");
      const owner = await cacheOwner(signal);
      if (!owner) return loadOptions(provider, index, parents, signal);
      optionsCache.setOwner(owner);
      const key = JSON.stringify([provider.provider_id, level.id, level.parent_level_id, parents.map(option => [option.level_id, option.value, option.ref.provider, option.ref.scope_type, option.ref.scope_id])]);
      return optionsCache.read(key, signal, shared => loadOptions(provider, index, parents, shared));
    },
    async resolve(provider, target, signal) {
      try {
        const {rawPath,effective} = await readScopeSelection(session(signal),provider.provider_id,target);
        const path = rawPath ? validateContext(provider,validateScopePath(rawPath,provider.provider_id,target??undefined)) : null;
        const expected = path?.path ?? [];
        if (effective.provider_id !== provider.provider_id || effective.path.length !== expected.length || effective.path.some((ref, index) => !sameRef(ref, expected[index]))) throw new Error("The effective workspace context did not match the selection.");
        signal.throwIfAborted();return { provider, path };
      } catch (error) {
        if (!signal.aborted) clearCaches();
        throw error;
      }
    },
    async resolveConfigured(providerId, target, signal, resolveOptions) {
      signal.throwIfAborted();
      const resolveController = new AbortController();
      const resolveSignal = AbortSignal.any([signal, resolveController.signal]);
      const providersPromise = (async () => {
        if (!providersCache) return loadProviders(signal);
        const owner = await cacheOwner(signal);
        if (!owner) return loadProviders(signal);
        providersCache.setOwner(owner);
        return providersCache.read("providers", signal, shared => loadProviders(shared));
      })();
      const rawResolvePromise = readScopeSelection(session(resolveSignal),providerId,target);
      void rawResolvePromise.catch(() => {});
      try {
        const list = await providersPromise;
        signal.throwIfAborted();
        let provider: ScopeProvider | undefined;
        if (resolveOptions?.singleProvider) {
          if (list.length !== 1) throw new Error("Expected one configured workspace hierarchy.");
          provider = list[0].provider_id === providerId ? list[0] : undefined;
        } else {
          provider = list.find(item => item.provider_id === providerId);
        }
        if (!provider) throw new Error("Unknown provider.");
        resolveOptions?.onResolving?.();
        try {
          const { rawPath, effective } = await rawResolvePromise;
          signal.throwIfAborted();
          const path = target ? validateContext(provider, validateScopePath(rawPath!, provider.provider_id, target)) : null;
          const expected = path?.path ?? [];
          if (effective.provider_id !== provider.provider_id || effective.path.length !== expected.length || effective.path.some((ref, index) => !sameRef(ref, expected[index]))) throw new Error("The effective workspace context did not match the selection.");
          return { provider, path };
        } catch (error) {
          if (!signal.aborted) clearCaches();
          throw error;
        }
      } finally {
        resolveController.abort();
      }
    },
  };
}

const scopeKeys = ["provider", "scopeType", "scopeId"] as const;
export function contextUrl(url: URL, context: WorkspaceContext): string {
  url.searchParams.set("provider", context.provider.provider_id);
  url.searchParams.set("scopeType", context.path?.scope.scope_type ?? "tenant");
  if (context.path) url.searchParams.set("scopeId", context.path.scope.scope_id);else url.searchParams.delete("scopeId");
  return url.pathname + url.search + url.hash;
}
export function retainScope(path: string, search: string): string {
  const url = new URL(path, "https://workspace.invalid"), current = new URLSearchParams(search);
  if (!url.searchParams.has('tenant') && current.has('tenant')) url.searchParams.set('tenant',current.get('tenant')!);
  if (!scopeKeys.some(key => url.searchParams.has(key))) for (const key of scopeKeys) {
    const value = current.get(key);if (value !== null) url.searchParams.set(key, value);
  }
  return url.pathname + url.search + url.hash;
}
