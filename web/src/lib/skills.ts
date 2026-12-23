import type { ResourceCatalogRow } from './resource-catalog.ts';
import type { WorkspaceContext } from './workspace-scope.ts';
import type { SkillsImportPreview } from './skills-import.ts';
import type { SkillsEditorView } from './skills-draft.ts';

export interface SkillsRecord extends ResourceCatalogRow {
  agents?: string[];
  ownerScope?: import('./responses/resources/admin_scopes.ts').ScopeRef | null;
  availabilitySource?: import('./resource-availability.ts').AvailabilitySource;
  scopeLabel?: string;
  scopeTone?: 'neutral' | 'info' | 'warning';
  scopeDetail?: string;
}

export interface SkillsDetail extends Omit<SkillsRecord, 'files'> {
  body: string;
  files: { path: string; size: number }[];
  revision: number;
  editable?: boolean | null;
  required_tools?: string[];
}

export interface SkillsCompanionView {
  id: string;
  title: string;
  contextKey: string;
  state: 'loading' | 'ready' | 'error';
  detail: SkillsDetail | null;
  readFile: (path: string, signal: AbortSignal) => Promise<string>;
  importDraft?: SkillsImportPreview;
  editor?: SkillsEditorView;
  edit?: { pending: boolean; error: string; start: () => void };
  readOnlyReason?: string;
}

export function skillsContextKey(context: WorkspaceContext): string {
  return JSON.stringify([context.provider.provider_id, context.path?.path ?? []]);
}

export const skillsCatalogColumns = (scoped: boolean) => [
  { field: 'name' as const, label: 'Name', sortable: true },
  { field: 'description' as const, label: 'Description', sortable: true },
  { field: 'source' as const, label: 'Source', sortable: true },
  { field: 'tags' as const, label: 'Tags', kind: 'tags' as const },
  { field: 'available' as const, label: 'Availability', kind: 'availability' as const, sortable: true },
  ...(scoped ? [{ field: 'scopeLabel' as const, label: 'Created in' }] : []),
];

export function skillsSearchValues(row: ResourceCatalogRow): readonly string[] {
  const skill = row as SkillsRecord;
  return [skill.name, skill.description, skill.source, ...(skill.tags ?? []), ...(skill.agents ?? [])];
}
