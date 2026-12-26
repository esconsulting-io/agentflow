import { routedViews } from './routed-views.ts';
import type { WorkspaceContext } from './workspace-scope';
import { contextLabel } from './workspace-scope.ts';
import type { KnowledgeBaseContentPage, KnowledgeBaseFile, KnowledgeBaseRefreshJob, KnowledgeBaseDocumentJob, DocumentContent } from "./responses/knowledge-bases.ts";
import type { KnowledgeBaseCreationPayload, KnowledgeBaseCreationReceipt } from './knowledge-base-creation.ts';
import type { KnowledgeBaseCreationOperation } from './knowledge-base-jobs.ts';
import type { KBSearchResponse } from "./responses/knowledge-bases.ts";
import type { KnowledgeBaseSearchRequest } from './knowledge-base-search.ts';

export const knowledgeBasesPath = routedViews.knowledgeBases.path;
export interface KnowledgeBaseSummary {
  id: string;
  name: string;
  description: string;
  group: string;
  files: number;
  chunks: number;
  updatedAt: string;
  status: string;
  requires_refresh: boolean;
  indexOperation?: 'refresh' | 'reindex' | null;
  iconColor?: string | null;
  icon?: string | null;
}
export interface KnowledgeBasesRepository {
  readonly mode: 'demo' | 'live';
  host(signal: AbortSignal): Promise<KnowledgeBasesHost>;
  list(options: { include_unavailable: true; signal: AbortSignal }): Promise<KnowledgeBaseSummary[]>;
  retrieve(id: string, signal: AbortSignal): Promise<KnowledgeBaseRecord>;
  files(id: string, signal: AbortSignal): Promise<KnowledgeBaseFile[]>;
  content(id: string, signal: AbortSignal): Promise<KnowledgeBaseContentPage>;
  document?(id:string,locator:{documentId:string|null;filePath:string|null},signal:AbortSignal):Promise<DocumentContent>;
  suggestSettings?: import('./knowledge-base-suggestions.ts').SuggestSettings;
  search?(id:string,request:KnowledgeBaseSearchRequest,signal:AbortSignal):Promise<KBSearchResponse>;
  creationOperations?(signal: AbortSignal): Promise<boolean>;
  create?(payload: KnowledgeBaseCreationPayload, idempotencyKey: string | null, signal: AbortSignal): Promise<KnowledgeBaseCreationReceipt>;
  operation?(id: string, signal: AbortSignal): Promise<KnowledgeBaseCreationOperation>;
  refresh?(id:string,operation:'refresh'|'reindex',signal:AbortSignal):Promise<KnowledgeBaseRefreshJob>;
  refreshStatus?(id:string,jobId:string,signal:AbortSignal):Promise<KnowledgeBaseRefreshJob>;
  delete?(id:string,signal:AbortSignal):Promise<void>;
  upload?(id:string,files:File[],signal:AbortSignal):Promise<KnowledgeBaseDocumentJob>;
  removeDocument?(id:string,documentId:string,generation:string,signal:AbortSignal):Promise<void>;
}
export interface KnowledgeBaseRecord extends KnowledgeBaseSummary {
  pdfImagesSkipped?: boolean;
  unreadableFiles?: string[];
  requiresReindex?: boolean;
  chunkSize: number | null;
  vectorDatabase: string | null;
  createdAt: string | null;
  visibility: 'public' | 'private' | null;
  agents: string[];
  processingStats: { totalFiles: number; totalChunks: number; averageChunkSize: number | null } | null;
}
export type KnowledgeBaseDetailTab = 'overview' | 'files' | 'content';
export type KnowledgeBaseDetailState = 'loading' | 'content-loading' | 'ready' | 'retrieve-error' | 'content-error' | 'pending';
export interface KnowledgeBasesHost {
  enabled: boolean;
  state: 'ready' | 'target-selection' | 'provisioning' | 'checking-tenant' | 'verification-error';
}
export type KnowledgeBaseSortField = 'name' | 'description' | 'group' | 'files' | 'chunks' | 'updatedAt';
export type KnowledgeBaseSort = { field: KnowledgeBaseSortField; direction: 'asc' | 'desc' } | null;
export const knowledgeBaseColumns: { field: KnowledgeBaseSortField; label: string; responsivePriority: 'primary' | 'secondary' | 'tertiary'; minWidth?: string }[] = [
  { field: 'name', label: 'Name', responsivePriority: 'primary', minWidth: '14rem' },
  { field: 'description', label: 'Description', responsivePriority: 'tertiary', minWidth: '16rem' },
  { field: 'group', label: 'Group', responsivePriority: 'secondary', minWidth: '6rem' },
  { field: 'files', label: 'Files', responsivePriority: 'secondary', minWidth: '3rem' },
  { field: 'chunks', label: 'Chunks', responsivePriority: 'tertiary', minWidth: '4rem' },
  { field: 'updatedAt', label: 'Updated', responsivePriority: 'secondary', minWidth: '7rem' },
];
export function sortKnowledgeBases(records: KnowledgeBaseSummary[], sort: KnowledgeBaseSort): KnowledgeBaseSummary[] {
  if (!sort) return records;
  const comparable = (row: KnowledgeBaseSummary): string | number => {
    switch (sort.field) {
      case 'updatedAt': return row.updatedAt ? Date.parse(row.updatedAt) : '';
      case 'group': return row.group.trim() || 'Uncategorized';
      default: return typeof row[sort.field] === 'string' ? String(row[sort.field]).trim() : row[sort.field];
    }
  };
  return [...records].sort((a, b) => {
    const left = comparable(a), right = comparable(b);
    const order = typeof left === 'number' && typeof right === 'number' ? left - right
      : typeof left === 'number' ? -1 : typeof right === 'number' ? 1
      : left.localeCompare(right, undefined, { numeric: true, sensitivity: 'base' });
    return (sort.direction === 'asc' ? 1 : -1) * order;
  });
}
export function knowledgeBasesContextKey(context: WorkspaceContext): string {
  return JSON.stringify([context.provider.provider_id, context.path?.path ?? []]);
}
export function knowledgeBaseContextLabel(context:WorkspaceContext):string {
  return context.path?`${context.provider.display_name||context.provider.label} / ${contextLabel(context)}`:contextLabel(context);
}
export function knowledgeBaseStatus(row: Pick<KnowledgeBaseSummary, 'status' | 'requires_refresh'>): { label: string; tone: 'warning' | 'success' | 'danger' | 'neutral' } {
  if (row.requires_refresh) return { label: 'Refresh required', tone: 'warning' };
  const status = row.status.trim();
  switch (status.toLowerCase()) {
    case 'submitted': case 'queued': case 'processing': return { label: 'Processing', tone: 'neutral' };
    case 'cancelled': return { label: 'Cancelled', tone: 'neutral' };
    case 'failed': return { label: 'Failed', tone: 'danger' };
    case 'completed': case 'complete': case 'ready': case '': return { label: 'Ready', tone: 'success' };
    default: return { label: status, tone: 'neutral' };
  }
}
export function parseKnowledgeBases(value: unknown): KnowledgeBaseSummary[] {
  if (!Array.isArray(value)) throw new Error('Invalid knowledge base list.');
  const ids = new Set<string>();
  return value.map(entry => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) throw new Error('Invalid knowledge base.');
    const row = entry as Record<string, unknown>;
    if (typeof row.id !== 'string' || !row.id.trim() || ids.has(row.id) || typeof row.name !== 'string' || !row.name.trim()) throw new Error('Invalid knowledge base identity.');
    ids.add(row.id);
    for (const field of ['description', 'group', 'updatedAt', 'status']) if (typeof row[field] !== 'string') throw new Error('Invalid knowledge base field.');
    for (const field of ['files', 'chunks']) if (!Number.isSafeInteger(row[field]) || Number(row[field]) < 0) throw new Error('Invalid knowledge base count.');
    if (row.updatedAt && !Number.isFinite(Date.parse(String(row.updatedAt))) || typeof row.requires_refresh !== 'boolean') throw new Error('Invalid knowledge base state.');
    return { id: row.id, name: row.name, description: row.description, group: row.group, files: row.files, chunks: row.chunks, updatedAt: row.updatedAt, status: row.status, requires_refresh: row.requires_refresh,
      indexOperation: row.indexOperation === 'refresh' || row.indexOperation === 'reindex' ? row.indexOperation : null,
      iconColor:typeof row.iconColor==='string'?row.iconColor:null,icon:typeof row.icon==='string'?row.icon:null } as KnowledgeBaseSummary;
  });
}
