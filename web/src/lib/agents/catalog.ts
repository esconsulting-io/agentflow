// Agent catalog for the selected workspace scope. Foundation-owned (existing browse behavior).
import { operations } from "./errors.ts";
import type { AgentCatalog, AgentSummary } from "../agents.ts";
import { agentsContextKey } from "../agents.ts";
import { isReadOnlySystemAgent } from "./access.ts";
import type { Handle, SdkAgentsContext } from "./sdk-context.ts";
import { availability, labelFor, policy } from "./sdk-context.ts";
import { agentScenes } from "./scenes/index.ts";
import { composePermissions } from "./scenes/registry.ts";
import { sdkRecordIcon } from '../record-icons.ts';

export interface CatalogRepository {
  readonly mode: "demo" | "live";
  readonly contextKey?: string;
  list(signal: AbortSignal): Promise<AgentCatalog>;
}
/** Every operation of CatalogRepository. Keep it complete: the compiler rejects a missing name. */
export const catalogOperations = operations<CatalogRepository>()(["list"]);
export function sdkCatalog(context: SdkAgentsContext): CatalogRepository {
  const { scope, options, handles } = context;
  return {
    mode: "live",
    contextKey: agentsContextKey(new URLSearchParams({ provider: options.providerId, scopeType: scope?.scope.scope_type ?? "tenant", scopeId: scope?.scope.scope_id ?? "" }).toString()),
    async list(signal) {
      const request = ++context.generation;
      const [agents, config] = await Promise.all([context.listAgents(signal), context.effectiveConfig(signal)]);
      if (new Set(agents.map(agent => agent.id)).size !== agents.length) throw new Error("Duplicate agent identity in the catalog.");
      // /agents includes specialists too. Only the reserved MainAgent is always on.
      const ordered = [...agents].sort((a, b) => Number(b.name === "MainAgent") - Number(a.name === "MainAgent"));
      signal.throwIfAborted();if (request !== context.generation) throw new Error("Agent catalog request was superseded.");
      const next = new Map<string, Handle>();
      const nextChildren = new Map<string, Set<string>>();
      const main = ordered.find(agent => agent.name === "MainAgent");
      if (main) next.set(main.id, { id: main.id, root: main.id, sub: false, row: { id: main.id, name: main.display_name || main.name, description: main.description ?? "", ...sdkRecordIcon(main), kind: "main", available: true, availabilitySetAt: "Tenant", createdAt: "Tenant", editable: scope === null && main.editable } });
      for(const agent of ordered){
        for(const parent of agent.agents){if(!nextChildren.has(parent.id))nextChildren.set(parent.id,new Set());nextChildren.get(parent.id)!.add(agent.id);}
        if(next.has(agent.id))continue;
        const ownership=policy(agent.id,config.resource_bindings,scope);if(!ownership.visible)continue;
        const identity={id:agent.id,kind:agent.source==="system"?"system" as const:"specialist" as const};
        const row:AgentSummary={...identity,name:agent.display_name||agent.name,description:agent.description??"",...sdkRecordIcon(agent),...ownership,...(options.tenantAvailability && !scope ? { available: agent.available, availabilitySetAt: "Tenant" } : availability(agent.id,config,scope)),editable:ownership.editable&&agent.editable&&!isReadOnlySystemAgent(identity)};
        next.set(agent.id,{id:agent.id,root:agent.agents[0]?.id??agent.id,sub:agent.role==="sub_agent",row});
      }
      context.effective = config;context.children = nextChildren;handles.clear();for (const [id, value] of next) handles.set(id, value);
      return { agents: [...handles.values()].map(value => ({ ...value.row })), context: { workspace: "AgentFlow workspace", product: scope?.segments[0]?.display_name || "Tenant", scope: scope ? labelFor(scope, scope.scope) : "Tenant" }, permissions: composePermissions(agentScenes, scope, { create: false, availability: scope !== null || options.tenantAvailability === true }) };
    },
  };
}
