import type { WorkspaceContext } from "./workspace-scope.ts";
import { agentSections, validateAgentConfig } from "./agents.ts";
import { withUnavailableOperations } from "./agents/repository.ts";
import { WriteRejectedError } from "./agents/write-outcome.ts";
import { createDemoAgentPrompts } from "./demo-agent-prompts.ts";
import { demoTenantIcons } from "./demo-tenant-icons.ts";
import type { AgentCatalog, AgentConfig, AgentDetail, AgentResources, AgentSummary, AgentsRepository, ResourceSection } from "./agents.ts";

type ObjectValue = Record<string, unknown>;
function object(value: unknown): ObjectValue {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Invalid agent response.");
  return value as ObjectValue;
}
function string(value: unknown): string { if (typeof value !== "string") throw new Error("Invalid agent response."); return value; }
function bool(value: unknown): boolean { if (typeof value !== "boolean") throw new Error("Invalid agent response."); return value; }
function array(value: unknown): unknown[] { if (!Array.isArray(value)) throw new Error("Invalid agent response."); return value; }
function strings(value: unknown): string[] { return array(value).map(string); }
function summary(value: unknown): AgentSummary {
  const a = object(value);
  if (!["main", "specialist", "system"].includes(String(a.kind))) throw new Error("Invalid agent kind.");
  const result: AgentSummary = { id: string(a.id), name: string(a.name), description: string(a.description), kind: a.kind as AgentSummary["kind"], available: bool(a.available), availabilitySetAt: string(a.availabilitySetAt), createdAt: string(a.createdAt), editable: bool(a.editable) };
  for (const key of ['icon', 'iconDisplay', 'iconUrl', 'iconColor'] as const) if (typeof a[key] === 'string') result[key] = a[key];
  if (!result.id || !result.name || result.kind === "main" && !result.available) throw new Error("Invalid agent response.");
  if (result.kind === "system") result.editable = false;
  return result;
}
type DemoAgentDetail = AgentDetail & { children: string[] };
function detail(value: unknown, id: string): DemoAgentDetail {
  const a = object(value), config = object(a.config);
  if (a.id !== id) throw new Error("The agent response does not match the selection.");
  return { id, config: Object.fromEntries(["name", "description", "model", "reasoning", "approval", "verbosity", "memory"].map(key => [key, string(config[key])])) as unknown as AgentConfig,
    instructions: string(a.instructions), startingPrompts: strings(a.startingPrompts), parents: strings(a.parents), children: strings(a.children) };
}
function resources(value: unknown): AgentResources {
  const data = object(value), result = {} as AgentResources;
  for (const { id } of agentSections) {
    if (id === "config" || id === "instructions") continue;
    const entries = array(data[id]).map(value => {
      const r = object(value);
      return { id: string(r.id), name: string(r.name), description: string(r.description), assigned: bool(r.assigned), available: bool(r.available) };
    });
    if (new Set(entries.map(r => r.id)).size !== entries.length) throw new Error("Duplicate resource identity.");
    result[id] = entries;
  }
  return result;
}

export function createDemoAgentsRepository(fetcher: typeof fetch = fetch, selectedContext?: WorkspaceContext): AgentsRepository {
  let catalog: AgentCatalog | null = null;
  const details = new Map<string, DemoAgentDetail>(), assignments = new Map<string, AgentResources>();
  const fixtureNames = new Map<string, string>();
  const fixtureIds = new Map<string, string>();
  const childChanges = new Map<string, Map<string, boolean>>();
  async function read(part: string, id: string | null, signal: AbortSignal) {
    const params = new URLSearchParams({ part });
    if (id) params.set("agent", id);
    const response = await fetcher(`/demo/agents.json?${params}`, { signal, cache: "no-store", headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error("Agent data is unavailable.");
    return object(await response.json());
  }
  function editable(id: string) {
    const agent = catalog?.agents.find(a => a.id === id);
    if (!agent || !agent.editable || agent.kind === "system") throw new Error("This agent is read only.");
    return agent;
  }
  function savedDetail(id: string) {
    const value = details.get(id);
    if (!value) throw new Error("Load this agent before editing.");
    return value;
  }
  const nameFor = (id: string) => catalog?.agents.find(agent => agent.id === id)?.name ?? fixtureNames.get(id) ?? id;
  const idFor = (name: string) => fixtureIds.get(name) ?? name;
  function parentIds(childId: string, savedNames: string[]) {
    const saved = new Set(savedNames.map(idFor));
    for (const [parentId, children] of childChanges) {
      if (children.get(childId) === true) saved.add(parentId);
      if (children.get(childId) === false) saved.delete(parentId);
    }
    return [...saved];
  }
  const visibleDetail = (value: DemoAgentDetail) => structuredClone({ ...value, parents: parentIds(value.id, value.parents).map(nameFor) });
  function childAssignments(id: string, signal: AbortSignal) {
    signal.throwIfAborted();
    const saved = new Set(savedDetail(id).children.map(idFor));
    for (const [childId, assigned] of childChanges.get(id) ?? []) {
      if (assigned) saved.add(childId);
      else saved.delete(childId);
    }
    return [...saved].map(childId => ({ id: childId, name: nameFor(childId) }));
  }
  return withUnavailableOperations({
    mode: "demo" as const,
    tenantIcons: demoTenantIcons(id => Boolean(catalog?.agents.some(agent => agent.icon === id))),
    ...createDemoAgentPrompts(details, editable),
    async list(signal) {
      const raw = await read("list", null, signal), context = object(raw.context), permissions = object(raw.permissions);
      const labels = selectedContext?.path?.segments.map(item => item.display_name) ?? ["Atlas", "Customer success"];
      const scope = selectedContext ? labels.at(-1) ?? "Tenant" : string(context.scope);
      const product = selectedContext ? labels[0] ?? "Tenant" : string(context.product);
      const listed = array(raw.agents).map(summary);
      for (const agent of listed) {
        fixtureNames.set(agent.id, agent.name);
        fixtureIds.set(agent.name, agent.id);
      }
      const agents = listed.filter(agent => !selectedContext || labels.includes(agent.createdAt));
      if (selectedContext) for (const agent of agents) agent.editable = agent.editable && agent.createdAt === scope;
      if (new Set(agents.map(a => a.id)).size !== agents.length) throw new Error("Duplicate agent identity.");
      for (const agent of agents) {
        const level = selectedContext?.path?.scope.scope_type || 'scope';
        agent.availabilitySource = {
          target: scope, createdIn: agent.createdAt === scope ? 'This ' + level.toLowerCase() : agent.createdAt,
          local: agent.createdAt !== scope && agent.availabilitySetAt === scope,
          parent: agent.createdAt === scope ? undefined : { name: agent.availabilitySetAt, enabled: agent.available },
        };
        const existing = catalog?.agents.find(a => a.id === agent.id);
        if (existing) Object.assign(agent, existing);
      }
      const next: AgentCatalog = { agents, context: { workspace: string(context.workspace), product, scope }, permissions: { create: false, availability: bool(permissions.availability) } };
      catalog = next;
      return structuredClone(next);
    },
    async detail(id, signal) {
      const raw = await read("detail", id, signal);
      const value = detail(object(raw.details)[id], id);
      const row = catalog?.agents.find(agent => agent.id === id);
      if (row) value.identity = { icon: row.icon, iconColor: row.iconColor, iconDisplay: row.iconDisplay, iconUrl: row.iconUrl };
      if (!details.has(id)) details.set(id, value);
      return visibleDetail(savedDetail(id));
    },
    async readChildAgents(id, signal) {
      return childAssignments(id, signal).map(child => child.name);
    },
    async readChildAgentAssignments(id, signal) {
      return childAssignments(id, signal);
    },
    async readChildAssignment(parentId, childId, signal) {
      return childAssignments(parentId, signal).some(child => child.id === childId);
    },
    async setChildAssignment(parentId, childId, assigned) {
      const parent = editable(parentId);
      const child = editable(childId);
      if (parent.id === childId || child.kind !== "specialist") {
        throw new WriteRejectedError("This child agent relationship can’t be changed.");
      }
      if (assigned) {
        const raw = await read("detail", childId, new AbortController().signal);
        const records = object(raw.details), visited = new Set<string>(), candidates = [parentId];
        while (candidates.length) {
          const id = candidates.pop()!;
          if (id === childId) throw new WriteRejectedError("This change would create a loop of agents handing work to each other.");
          if (visited.has(id)) continue;
          visited.add(id);
          const saved = records[id] ? detail(records[id], id).parents : [];
          candidates.push(...parentIds(id, saved));
        }
      }
      if (!childChanges.has(parentId)) childChanges.set(parentId, new Map());
      childChanges.get(parentId)!.set(childId, assigned);
      return assigned;
    },
    async resources(id, signal) {
      const raw = await read("resources", id, signal), value = resources(object(raw.resources)[id]);
      const previous = assignments.get(id);
      if (previous) for (const section of Object.keys(value) as ResourceSection[]) {
        const retained = new Map(previous[section].map(resource => [resource.id, resource]));
        const currentIds = new Set(value[section].map(resource => resource.id));
        value[section] = [
          ...value[section].map(resource => ({ ...resource, assigned: retained.get(resource.id)?.assigned ?? resource.assigned })),
          ...previous[section].filter(resource => resource.assigned && !currentIds.has(resource.id)).map(resource => ({ ...resource, available: false })),
        ];
      }
      assignments.set(id, value);
      return structuredClone(value);
    },
    async saveConfig(id, config, fields) {
      const row = editable(id), error = validateAgentConfig(config);
      if (error) throw new Error(error);
      const current = savedDetail(id), next = { ...config, name: config.name.trim(), description: config.description.trim() };
      current.config = structuredClone(next);
      if (fields?.icon !== undefined) Object.assign(row, { icon: fields.icon, iconUrl: null, iconDisplay: null });
      if (fields?.icon_color !== undefined) row.iconColor = fields.icon_color;
      current.identity = { icon: row.icon, iconColor: row.iconColor, iconDisplay: row.iconDisplay, iconUrl: row.iconUrl };
      Object.assign(row, { name: next.name, description: next.description });
      return visibleDetail(current);
    },
    async saveResources(id, section, ids) {
      editable(id);const value = assignments.get(id);
      if (!value) throw new Error("Load resources before changing assignments.");
      const selected = new Set(ids);
      if (ids.some(id => !value[section].some(r => r.id === id && (r.available || r.assigned)))) throw new Error("A selected resource is unavailable.");
      value[section].forEach(r => r.assigned = selected.has(r.id));
      return structuredClone(value);
    },
    async setAvailability(id, available, reset = false) {
      const agent = catalog?.agents.find(a => a.id === id);
      if (!agent || agent.kind === "main" || !catalog?.permissions.availability) throw new Error("Availability cannot be changed.");
      const source = agent.availabilitySource;
      if (reset && !source?.local) throw new Error('No local override.');
      agent.available = reset ? source?.parent?.enabled ?? available : available;
      agent.availabilitySetAt = reset && source?.parent ? source.parent.name : catalog.context.scope;
      if (source?.parent) source.local = !reset;
      return structuredClone(agent);
    },
  }, "it is not part of preview mode.");
}
