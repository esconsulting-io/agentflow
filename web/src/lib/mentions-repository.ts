import type { WorkspaceContext } from './workspace-scope';
import type { MentionMutations } from './mentions-mutations';
import type { MentionSearch } from './mentions-search';
import type { MentionAvailability } from './mentions-availability';
import type { MentionDeletion } from './mentions-delete';
import type { MentionCreation } from './mentions-create';

export interface MentionTypeSummary {
  id: string;
  key: string;
  label: string;
  description: string;
  trigger: '@' | '#' | '/';
  providerKey: string;
  enabled: boolean;
  locked: boolean;
  isSystem: boolean;
  icon: string;
  iconColor: string;
}
export interface MentionProvider {
  key: string; label: string;
  genericSearchAvailable?: boolean;
  genericHydrationAvailable?: boolean;
  configSchema?: Record<string, unknown>;
}
export interface MentionTypeDetail extends MentionTypeSummary {
  sourceConfig: Record<string, unknown>;
  sourceConfigAvailable: boolean;
  displayConfig: Record<string, unknown>;
  drawerConfig: Record<string, unknown>;
  hoverConfig: Record<string, unknown>;
  enrichmentConfig: Record<string, unknown>;
  refConfig: Record<string, unknown>;
  origin: string;
  provider: string;
  drawerType: string;
}
export interface MentionsCompanionView {
  contextKey: string; id: string; key: string; title: string;
  state: 'loading' | 'ready' | 'error';
  detail: MentionTypeDetail | null;
  providers: readonly MentionProvider[];
  canManageTenant: boolean | null;
  mutations?: MentionMutations;
  reloadSourceConfig?: () => void;
  search?: MentionSearch;
  availability?: MentionAvailability;
  deletion?: MentionDeletion;
  creation?: MentionCreation;
}
export type MentionsHostState = 'ready' | 'target-selection' | 'checking' | 'provisioning' | 'verification-error';
export interface MentionsHost { state: MentionsHostState; canManageTenant: boolean | null; canUpdate?: boolean; canSearch?: boolean; canSetEnabled?: boolean; canDelete?: boolean; canCreate?: boolean; operationsUrl?: string }
export interface MentionConsumerInvalidation { contextKey: string; id: string; key: string; reason: 'definition' | 'availability' | 'delete' | 'create'; invalidate: ['manifest', 'search'] }
export interface MentionSearchOption { id: string; name: string; subtitle?: string }
export interface MentionUpdateInput {
  label: string; description: string; trigger: '@' | '#' | '/'; icon: string; icon_color: string; provider_key: string;
  source_config: Record<string, unknown>; display_config: Record<string, unknown>; hover_config: Record<string, unknown>;
  enrichment_config: Record<string, unknown>; drawer_config: Record<string, unknown>;
}
export type MentionUpdateResult = { outcome: 'accepted'; record: MentionTypeDetail } |
  { outcome: 'partial'; record: MentionTypeDetail; availability: 'rejected' | 'unconfirmed'; message: string };
export class MentionSaveRejected extends Error {}
export class MentionAvailabilityRejected extends Error {}
export class MentionDeleteRejected extends Error {}
export class MentionCreateRejected extends Error {}
export interface MentionCreateInput extends MentionUpdateInput { key: string; is_enabled: boolean }
export type MentionCreationOutcome = { status: 'created'; id: string } | { status: 'unconfirmed' };
export interface MentionsRepository {
  readonly mode: 'preview' | 'sdk';
  readonly contextKey: string;
  subscribeHost?(listener: (host: MentionsHost) => void): () => void;
  cachedHost?(): MentionsHost | null;
  cachedSnapshot?(): { records: MentionTypeSummary[]; providers: MentionProvider[] } | null;
  hostAndSnapshot?(signal: AbortSignal): Promise<{ host: MentionsHost; records?: MentionTypeSummary[]; providers?: MentionProvider[]; listError?: unknown; providersError?: unknown }>;
  warmUp?(): void;
  retire?(): void;
  host(signal: AbortSignal): Promise<MentionsHost>;
  list(options: { enabledOnly: false }, signal: AbortSignal): Promise<MentionTypeSummary[]>;
  providers(signal: AbortSignal): Promise<MentionProvider[]>;
  retrieve(id: string, options: { includeSourceConfig: boolean }, signal: AbortSignal): Promise<MentionTypeDetail>;
  update?(identity: { id: string; key: string; operationId: string }, input: MentionUpdateInput, signal: AbortSignal): Promise<MentionUpdateResult>;
  search?(id: string, query: string, options: { limit: 5 }, signal: AbortSignal): Promise<MentionSearchOption[]>;
  setEnabled?(identity: { id: string; key: string; operationId: string }, enabled: boolean, signal: AbortSignal): Promise<void>;
  delete?(identity: { id: string; key: string; operationId: string }, signal: AbortSignal): Promise<void>;
  create?(identity: { operationId: string }, input: MentionCreateInput, signal: AbortSignal): Promise<{ id: string }>;
  creationOutcome?(identity: { operationId: string; key: string }, signal: AbortSignal): Promise<MentionCreationOutcome>;
}
export type MentionsSortField = 'label' | 'description' | 'trigger' | 'provider';
export type MentionsSort = { field: MentionsSortField; direction: 'asc' | 'desc' } | null;

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid mention response.');
  return value as Record<string, unknown>;
}
function identity(value: unknown): string {
  if (typeof value !== 'string' || !value.trim()) throw new Error('Invalid mention identity.');
  return value;
}
function optionalText(value: unknown, fallback = ''): string {
  if (value === undefined || value === null) return fallback;
  if (typeof value !== 'string') throw new Error('Invalid mention text.');
  return value;
}
function optionalBoolean(value: unknown, fallback: boolean): boolean {
  if (value === undefined) return fallback;
  if (typeof value !== 'boolean') throw new Error('Invalid mention state.');
  return value;
}
export function parseMentionsHost(value: unknown): MentionsHost {
  const row = record(value);
  if (!['ready', 'target-selection', 'checking', 'provisioning', 'verification-error'].includes(String(row.state)) ||
      row.canManageTenant !== null && typeof row.canManageTenant !== 'boolean') throw new Error('Invalid mention host.');
  if (row.operationsUrl !== undefined && (typeof row.operationsUrl !== 'string' || !row.operationsUrl.startsWith('/demo/') || /[?#\\]/.test(row.operationsUrl))) throw new Error('Invalid mention preview operations URL.');
  return { state: row.state as MentionsHostState, canManageTenant: row.canManageTenant as boolean | null,
    ...(row.canUpdate !== undefined ? { canUpdate: optionalBoolean(row.canUpdate, false) } : {}),
    ...(row.canSearch !== undefined ? { canSearch: optionalBoolean(row.canSearch, false) } : {}),
    ...(row.canSetEnabled !== undefined ? { canSetEnabled: optionalBoolean(row.canSetEnabled, false) } : {}),
    ...(row.canDelete !== undefined ? { canDelete: optionalBoolean(row.canDelete, false) } : {}),
    ...(row.canCreate !== undefined ? { canCreate: optionalBoolean(row.canCreate, false) } : {}),
    ...(row.operationsUrl !== undefined ? { operationsUrl: row.operationsUrl as string } : {}) };
}
export function parseMentionTypes(value: unknown): MentionTypeSummary[] {
  if (!Array.isArray(value)) throw new Error('Invalid mention inventory.');
  const ids = new Set<string>();
  return value.map(entry => {
    const row = record(entry), id = identity(row.id), key = identity(row.key);
    if (ids.has(id) || !['@', '#', '/'].includes(String(row.trigger))) throw new Error('Invalid mention inventory.');
    ids.add(id);
    return { id, key, label: optionalText(row.label, key) || key, description: optionalText(row.description),
      trigger: row.trigger as MentionTypeSummary['trigger'], providerKey: optionalText(row.provider_key),
      enabled: optionalBoolean(row.is_enabled, true), locked: optionalBoolean(row.locked, false), isSystem: optionalBoolean(row.is_system, false),
      icon: optionalText(row.icon, 'keyword-tag'), iconColor: optionalText(row.icon_color, 'gray') };
  });
}
export function parseMentionProviders(value: unknown): MentionProvider[] {
  if (!Array.isArray(value)) throw new Error('Invalid mention providers.');
  const keys = new Set<string>();
  return value.map(entry => {
    const row = record(entry), key = identity(row.key), label = identity(row.label);
    if (keys.has(key)) throw new Error('Duplicate mention provider.');
    keys.add(key);
    const schema = row.config_schema === undefined || row.config_schema === null ? {} : record(row.config_schema);
    return { key, label, configSchema: structuredClone(schema),
      ...(row.generic_search_available !== undefined ? { genericSearchAvailable: optionalBoolean(row.generic_search_available, true) } : {}),
      ...(row.generic_hydration_available !== undefined ? { genericHydrationAvailable: optionalBoolean(row.generic_hydration_available, true) } : {}) };
  });
}
export function parseMentionSearchOptions(value: unknown): MentionSearchOption[] {
  if (!Array.isArray(value)) throw new Error('Invalid mention search results.');
  const ids = new Set<string>();
  return value.map(entry => {
    const row = record(entry), id = identity(row.id);
    if (ids.has(id) || typeof row.name !== 'string' || !row.name.trim() || row.subtitle != null && typeof row.subtitle !== 'string') throw new Error('Invalid mention search option.');
    ids.add(id);
    const subtitle = typeof row.subtitle === 'string' ? row.subtitle.trim() : '';
    return { id, name: row.name, ...(subtitle ? { subtitle } : {}) };
  });
}
export function parseMentionDetail(value: unknown, expectedId: string): MentionTypeDetail {
  const row = record(value), summary = parseMentionTypes([row])[0];
  if (summary.id !== expectedId) throw new Error('Mention detail identity does not match selection.');
  const config = (key: string) => row[key] === undefined || row[key] === null ? {} : structuredClone(record(row[key]));
  return { ...summary, sourceConfig: config('source_config'), sourceConfigAvailable: row.source_config !== undefined && row.source_config !== null,
    displayConfig: config('display_config'), drawerConfig: config('drawer_config'), hoverConfig: config('hover_config'),
    enrichmentConfig: config('enrichment_config'), refConfig: config('ref_config'), origin: optionalText(row.origin), provider: optionalText(row.provider), drawerType: optionalText(row.drawer_type) };
}
export function mentionsContextKey(context: WorkspaceContext): string {
  return JSON.stringify([context.provider.provider_id, context.path?.scope ?? null, context.path?.path ?? []]);
}
export function mentionProviderLabel(type: MentionTypeSummary, providers: readonly MentionProvider[]): string {
  return providers.find(provider => provider.key === type.providerKey)?.label ?? (type.providerKey || '—');
}
export function visibleMentionTypes(records: readonly MentionTypeSummary[], providers: readonly MentionProvider[], query: string, sort: MentionsSort): MentionTypeSummary[] {
  const normalized = query.trim().toLocaleLowerCase();
  const rows = records.filter(row => `${row.label} ${row.key} ${row.description} ${row.trigger} ${row.providerKey}`.toLocaleLowerCase().includes(normalized));
  const compare = (a: string, b: string) => a.localeCompare(b, undefined, { sensitivity: 'base' });
  const value = (row: MentionTypeSummary) => !sort || sort.field === 'label' ? row.label : sort.field === 'provider' ? mentionProviderLabel(row, providers) : row[sort.field];
  return rows.sort((a, b) => (sort?.direction === 'desc' ? -1 : 1) * compare(value(a), value(b)) || compare(a.label, b.label) || compare(a.id, b.id));
}
