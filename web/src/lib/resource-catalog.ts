export const resourceCatalogs = {
  skills: { path: "/configuration/skills", label: "Skills", icon: "page.skills", empty: "No skills yet" },
  "knowledge-bases": { path: "/context/knowledge-bases", label: "Knowledge Bases", icon: "page.knowledge-bases", empty: "No knowledge bases yet" },
} as const;
export type ResourceCatalogSection = keyof typeof resourceCatalogs;
export interface ResourceCatalogRow {
  id: string;
  name: string;
  description: string;
  source: "System" | "User";
  available: boolean;
  tags?: string[];
  group?: string;
  files?: number;
  chunks?: number;
  updatedAt?: string;
  scopeLabel?: string;
}
type CatalogField = Exclude<keyof ResourceCatalogRow, "id">;
export interface CatalogColumn { field: CatalogField; label: string; sortable?: boolean; kind?: "number" | "date" | "tags" | "availability" }
export const resourceCatalogColumns: Record<ResourceCatalogSection, readonly CatalogColumn[]> = {
  skills: [
    { field: "name", label: "Name", sortable: true },
    { field: "description", label: "Description" },
    { field: "source", label: "Source", sortable: true },
    { field: "tags", label: "Tags", kind: "tags" },
    { field: "available", label: "Available", sortable: true, kind: "availability" },
  ],
  "knowledge-bases": [
    { field: "name", label: "Name", sortable: true },
    { field: "description", label: "Description" },
    { field: "group", label: "Group", sortable: true },
    { field: "files", label: "Files", sortable: true, kind: "number" },
    { field: "chunks", label: "Chunks", sortable: true, kind: "number" },
    { field: "updatedAt", label: "Updated", sortable: true, kind: "date" },
    { field: "source", label: "Source", sortable: true },
    { field: "available", label: "Available", sortable: true, kind: "availability" },
  ],
};

export async function loadDemoResourceCatalog(section: ResourceCatalogSection, signal: AbortSignal): Promise<ResourceCatalogRow[]> {
  const response = await fetch(`/demo/catalogs/${section}.json`, { signal, cache: "no-store" });
  if (!response.ok) throw new Error("Could not load the resource catalog.");
  const value: unknown = await response.json();
  if (!Array.isArray(value)) throw new Error("Invalid catalog response.");
  const ids = new Set<string>();
  return value.map(entry => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) throw new Error("Invalid catalog row.");
    const row = entry as Record<string, unknown>;
    if (typeof row.id !== "string" || !row.id.trim() || ids.has(row.id) || typeof row.name !== "string" || !row.name.trim() || !["System", "User"].includes(String(row.source))) throw new Error("Invalid catalog identity.");
    ids.add(row.id);
    for (const column of resourceCatalogColumns[section]) {
      const field = row[column.field];
      const valid = column.kind === "number" ? typeof field === "number" && Number.isSafeInteger(field) && field >= 0
        : column.kind === "availability" ? typeof field === "boolean"
        : column.kind === "tags" ? Array.isArray(field) && field.every(tag => typeof tag === "string")
        : column.kind === "date" ? typeof field === "string" && (!field || Number.isFinite(Date.parse(field)))
        : typeof field === "string";
      if (!valid) throw new Error("Invalid catalog field.");
    }
    return entry as ResourceCatalogRow;
  });
}
