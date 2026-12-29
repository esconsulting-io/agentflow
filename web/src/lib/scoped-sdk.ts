import type { ScopePath } from "./responses/resources/admin_scopes.ts";
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';

export function requiresPersonalScope(body: unknown): boolean {
  if (!body || typeof body !== 'object') return false;
  if ('code' in body && body.code === 'personal_scope_required') return true;
  return 'detail' in body && body.detail === 'A verified selected scope is required for personal Wiki and Memory.';
}

export function validateScopePath(path: ScopePath, provider: string, target?: ScopeRef): ScopePath {
  if (!path.resolved || path.provider_id !== provider || !path.path.length ||
      path.path.some(ref => ref.provider !== provider || !ref.scope_type || !ref.scope_id) ||
      path.scope.provider !== provider ||
      path.path.at(-1)?.scope_id !== path.scope.scope_id || path.path.at(-1)?.scope_type !== path.scope.scope_type ||
      target && (target.provider !== path.scope.provider || target.scope_type !== path.scope.scope_type || target.scope_id !== path.scope.scope_id)) {
    throw new Error("The selected workspace scope could not be authorized.");
  }
  return structuredClone(path);
}

export function scopeSelectionHeaders(path: ScopePath | null): Record<string, string> {
  if (!path) return {};
  return {
    "X-AgentFlow-Scope-Provider": path.scope.provider,
    "X-AgentFlow-Scope-Type": path.scope.scope_type,
    "X-AgentFlow-Scope-Id": path.scope.scope_id,
    "X-AgentFlow-Scope-Path": JSON.stringify(path.path.map(ref => ({ provider: ref.provider, scopeType: ref.scope_type, scopeId: ref.scope_id }))),
  };
}

export function scopedHeaders(extra: Record<string,string>, path: ScopePath | null): Record<string,string> {
  const unscoped = Object.fromEntries(Object.entries(extra).filter(([name]) => !name.toLowerCase().startsWith("x-agentflow-scope-")));
  return { ...unscoped, ...scopeSelectionHeaders(path) };
}
