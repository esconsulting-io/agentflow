import { routedViews } from './routed-views.ts';
import type { RecordIconFields } from './record-icons';
export const toolsPath = routedViews.tools.path;
export const toolsSections = [
  { id: "tools", label: routedViews.tools.tabs.tools.label, add: "Add tool", empty: "No tools yet", description: "Add a tool or import tools from an MCP server to make them available to agents." },
  { id: "mcp-servers", label: routedViews.tools.tabs["mcp-servers"].label, add: "Add MCP", empty: "No MCPs yet", description: "Add an MCP server to manage its connection, credentials, and tools." },
  { id: "integrations", label: routedViews.tools.tabs.integrations.label, add: "Add integration", empty: "No integrations yet", description: "Add an integration to configure credentials and connect an external service." },
] as const;
export type ToolsSection = typeof toolsSections[number]["id"];
export type CatalogField = "name" | "description" | "enabled" | "group" | "status" | "credentials" | "connection" | "installation" | "tools";
export interface CatalogColumn { field: CatalogField; label: string; sortable?: boolean; kind?: "state" | "number"; }
export type CatalogRow = RecordIconFields & { id: string; name: string; description: string; tools?: number; toolInfo?: import('./tool-settings').ToolInfo; mcpInfo?: import("./responses/mcp.ts").McpServer; integrationInfo?: import("./responses/integrations.ts").Integration } & Partial<Record<Exclude<CatalogField, "tools">, string>>;
export type { ToolsRepository as ToolsCatalogRepository } from './tools-repository';
export const catalogColumns: Record<ToolsSection, readonly CatalogColumn[]> = {
  tools: [
    { field: "name", label: "Name", sortable: true },
    { field: "description", label: "Description" },
    { field: "enabled", label: "Enabled", sortable: true, kind: "state" },
    { field: "group", label: "Group", sortable: true },
  ],
  "mcp-servers": [
    { field: "name", label: "Server", sortable: true },
    { field: "description", label: "Description" },
    { field: "status", label: "Status", sortable: true, kind: "state" },
    { field: "credentials", label: "Credentials" },
    { field: "connection", label: "Connection test", sortable: true, kind: "state" },
    { field: "tools", label: "Tools", sortable: true, kind: "number" },
  ],
  integrations: [
    { field: "name", label: "Integration", sortable: true },
    { field: "description", label: "Description" },
    { field: "installation", label: "Installation", sortable: true, kind: "state" },
    { field: "credentials", label: "Credentials" },
    { field: "connection", label: "Connection test", sortable: true, kind: "state" },
  ],
};

export function toolsSection(search: string): ToolsSection {
  const value = new URLSearchParams(search).get("section");
  return toolsSections.find(section => section.id === value)?.id ?? "tools";
}

export function toolsSectionPath(section: ToolsSection, search: string): string {
  const params = new URLSearchParams(search);
  if (section === "tools") params.delete("section");
  else params.set("section", section);
  return toolsPath + (params.size ? `?${params}` : "");
}

export function visibleCatalogRows(rows: readonly CatalogRow[], query: string, field: CatalogField, direction: "asc" | "desc", group = ""): CatalogRow[] {
  const normalized = query.trim().toLocaleLowerCase();
  const sign = direction === "asc" ? 1 : -1;
  return rows.filter(row => (!group || row.group?.trim() === group) && `${row.name} ${row.toolInfo?.name ?? ''} ${row.description}`.toLocaleLowerCase().includes(normalized))
    .sort((a, b) => {
      const left = a[field] ?? "", right = b[field] ?? "";
      const order = typeof left === "number" && typeof right === "number" ? left - right : String(left).localeCompare(String(right));
      return sign * (order || a.id.localeCompare(b.id));
    });
}
