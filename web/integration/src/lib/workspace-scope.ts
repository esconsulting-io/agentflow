import type { ScopePathResponse as ScopePath, ScopeProviderResponse as ScopeProvider, ScopeRefResponse as ScopeRef } from "@es-agentflow/sdk";
import { validateScopePath } from "./scoped-sdk.js";

export interface WorkspaceContext { provider: ScopeProvider; path: ScopePath | null }
export const sameRef = (a: ScopeRef, b: ScopeRef) => a.provider === b.provider && a.scope_type === b.scope_type && a.scope_id === b.scope_id;
export function contextLabel(context: WorkspaceContext): string {
  return context.path?.segments.map(segment => segment.display_name || segment.label).join(" / ") || "Tenant level";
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
