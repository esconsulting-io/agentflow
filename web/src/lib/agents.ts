import type { AppIconName } from "./icons";
import type { RecordIconFields } from './record-icons';

export const agentsPath = "/configuration/agents";
export const AGENT_PAGE_SIZE = 10;
export const agentSettingsLabel = "Agent Settings";
export const agentSections = [
  { id: "config", label: "Config", icon: "area.configuration", description: "Identity, model, response settings, and agent relationships." },
  { id: "instructions", label: "Instructions", icon: "page.files", description: "" },
  { id: "skills", label: "Skills", icon: "page.skills" },
  { id: "artifacts", label: "Artifacts", icon: "page.artifacts" },
  { id: "tools", label: "Tools", icon: "page.tools" },
  { id: "knowledge-bases", label: "Knowledge Bases", icon: "page.knowledge-bases" },
  { id: "guardrails", label: "Guardrails", icon: "page.guardrails", description: "Policies and safeguards applied to this agent." },
] as const satisfies readonly { id: string; label: string; icon: AppIconName; description?: string }[];
export type AgentSection = typeof agentSections[number]["id"];
export type ResourceSection = Exclude<AgentSection, "config" | "instructions">;
export type AgentKind = "main" | "specialist" | "system";

export interface AgentSummary extends RecordIconFields {
  id: string;
  name: string;
  description: string;
  kind: AgentKind;
  available: boolean;
  availabilitySetAt: string;
  availabilitySource?: import('./resource-availability.ts').AvailabilitySource;
  createdAt: string;
  editable: boolean;
}
export interface AgentConfig {
  name: string;
  description: string;
  model: string;
  reasoning: string;
  approval: string;
  verbosity: string;
  memory: string;
}
export interface AgentDetail {
  id: string;
  identity?: RecordIconFields;
  config: AgentConfig;
  instructions: string;
  startingPrompts: string[];
  parents: string[];
  instructionsEditable?: boolean;
  configChoices?: Partial<Record<keyof AgentConfig, string[]>>;
}
export interface AgentResource extends RecordIconFields { id: string; name: string; description: string; assigned: boolean; available: boolean; toolType?: "Custom" | "MCP" }
export type AgentResources = Record<ResourceSection, AgentResource[]>;
export interface AgentCatalog {
  agents: AgentSummary[];
  context: { workspace: string; product: string; scope: string };
  permissions: { create: boolean; availability: boolean };
}
// The repository contract is composed from per-domain modules in ./agents/.
export type { AgentsRepository } from "./agents/repository.ts";
export function agentsContextKey(search: string): string {
  const params = new URLSearchParams(search);
  return JSON.stringify([params.get("provider") || "", params.get("scopeType") || "tenant", params.get("scopeId") || ""]);
}
export interface AgentsRoute {
  kind: "list" | "detail" | "other" | "unknown";
  createRequested?: true;
  agentId: string | null;
  section: AgentSection;
  query: string;
  sort: "name" | "description";
  direction: "asc" | "desc";
  search: string;
  pathname: string;
}
export const agentCreateSegment = "new";
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export function parseAgentsRoute(pathname: string, search = ""): AgentsRoute {
  const params = new URLSearchParams(search);
  const route: AgentsRoute = {
    kind: "other", agentId: null, section: "config", pathname,
    query: params.get("q") ?? "", sort: params.get("sort") === "description" ? "description" : "name",
    direction: params.get("dir") === "desc" ? "desc" : "asc", search,
  };
  if (pathname === agentsPath) return { ...route, kind: "list" };
  if (!pathname.startsWith(agentsPath + "/")) return route;
  const segments = pathname.slice(agentsPath.length + 1).split("/");
  const [id, section = "config"] = segments;
  if (id === agentCreateSegment && segments.length <= 2 && agentSections.some(item => item.id === section)) {
    return { ...route, kind: "list", pathname: agentsPath, createRequested: true };
  }
  if (segments.length > 2 || !uuid.test(id) || !agentSections.some(item => item.id === section)) return { ...route, kind: "unknown" };
  return { ...route, kind: "detail", agentId: id, section: section as AgentSection };
}
export function agentCreatePath(section: AgentSection = "config", search = "") {
  return `${agentsPath}/${agentCreateSegment}/${section}${search}`;
}
export function agentPath(id: string, section: AgentSection = "config", search = "") {
  return `${agentsPath}/${encodeURIComponent(id)}/${section}${search}`;
}
export function visibleAgents(agents: readonly AgentSummary[], route: Pick<AgentsRoute, "query" | "sort" | "direction">) {
  const query = route.query.trim().toLocaleLowerCase();
  const sign = route.direction === "asc" ? 1 : -1;
  return agents.filter(agent => `${agent.name} ${agent.description}`.toLocaleLowerCase().includes(query))
    .sort((a, b) => sign * (a[route.sort].localeCompare(b[route.sort]) || a.id.localeCompare(b.id)));
}
export function validateAgentConfig(config: AgentConfig): string | null {
  if (!config.name.trim()) return "Enter an agent name.";
  if ([...config.name.trim()].length > 120) return "Use 120 characters or fewer for the name.";
  return null;
}
