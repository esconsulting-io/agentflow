import type { ScopeOption, ScopePath, ScopeProvider } from "./responses/resources/admin_scopes.ts";
import type { ScopeDirectory, WorkspaceContext } from "./workspace-scope.ts";
import { sameRef } from "./workspace-scope.ts";

const provider: ScopeProvider = { id: "demo", provider_id: "demo", label: "Products", display_name: "Products", description: null, metadata: {},
  levels: ["Product", "Department", "Team"].map((label, index, labels) => ({ id: label.toLowerCase(), label, parent_level_id: index ? labels[index - 1].toLowerCase() : null, required: index === 0, description: null, placeholder: null, search_placeholder: null, empty_label: null, metadata: {} })) };
function option(value: string, label: string, index: number, parent?: ScopeOption): ScopeOption {
  return { id: value, value, label, display_name: label, level_id: provider.levels[index].id, description: null, disabled: false, metadata: {},
    parent_level_id: parent?.level_id ?? null, parent_value: parent?.value ?? null, parent_ref: parent?.ref ?? null,
    ref: { provider: "demo", scope_type: provider.levels[index].id, scope_id: value } };
}
const atlas = option("atlas", "Atlas", 0), boreal = option("boreal", "Boreal", 0);
const success = option("customer-success", "Customer success", 1, atlas), operations = option("operations", "Operations", 1, atlas), research = option("research", "Research", 1, boreal);
const records = [atlas, boreal, success, operations, research, option("support", "Support", 2, success), option("delivery", "Delivery", 2, success), option("platform", "Platform", 2, operations)];
function pathFor(selected: ScopeOption): ScopePath {
  const segments = [selected];let parent = selected.parent_ref;
  while (parent) { const record = records.find(item => sameRef(item.ref, parent!))!;segments.unshift(record);parent = record.parent_ref; }
  return { provider_id: "demo", scope: selected.ref, path: segments.map(item => item.ref), segments, resolved: true };
}
export const defaultDemoContext: WorkspaceContext = { provider, path: pathFor(success) };
export const demoScopeDirectory: ScopeDirectory = {
  async providers(signal) { signal.throwIfAborted();return structuredClone([provider]); },
  async options(_provider, index, parents, signal) { signal.throwIfAborted();return structuredClone(records.filter(item => item.level_id === provider.levels[index].id && item.parent_value === (parents.at(-1)?.value ?? null))); },
  async resolve(_provider, target, signal) { signal.throwIfAborted();const selected = target ? records.find(item => sameRef(item.ref, target)) : null;if (target && !selected) throw new Error("Unknown demo context.");return structuredClone({ provider, path: selected ? pathFor(selected) : null }); },
};
