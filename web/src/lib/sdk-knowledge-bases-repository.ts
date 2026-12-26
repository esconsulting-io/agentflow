import { settingsPreview } from './knowledge-base-suggestions.ts';
import {
  previewKnowledgeBaseApiV1KnowledgeBasesPreviewPost, previewWebsiteKnowledgeBaseApiV1KnowledgeBasesWebsitePreviewPost,
  createKbFromFilesApiV1KnowledgeBasesPost, createKbFromUrlApiV1KnowledgeBasesFromUrlPost,
  deleteKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdDelete, getBatchOutputApiV1BatchesBatchIdOutputGet,
  getBatchStatusApiV1BatchesBatchIdGet,
  removeRetainedSourceApiV1KnowledgeBasesKnowledgeBaseIdSourcesDocumentIdDelete, searchKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdSearchPost,
  uploadKbDocumentsApiV1KnowledgeBasesKnowledgeBaseIdDocumentsPost,
  browseKbContentApiV1KnowledgeBasesKnowledgeBaseIdContentGet,
  getDocumentViewerApiV1DocumentsViewerGet, getKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGet,
  listKbFilesApiV1KnowledgeBasesKnowledgeBaseIdFilesGet,
} from '@es-agentflow/sdk';
import type {WorkspaceSession} from './core-session.ts';
import { everyKnowledgeBase } from './agents/knowledge-base-pages.ts';
import {readKbSourceInventory} from './sdk-kb-source-inventory.ts';
import {indexRequests, kbIndexOperation} from './sdk-kb-index-operation.ts';
import {readKnowledgeBaseIndexJob} from './knowledge-base-jobs.ts';
import { parseKnowledgeBaseCreateJob, parseKBSearchResponse, parseKnowledgeBaseDocumentJob, parseKnowledgeBaseRefreshJob, parseKnowledgeBaseFile, parseKnowledgeBaseDetail, parseKnowledgeBaseContentPage, parseDocumentContent } from "./responses/knowledge-bases.ts";
import { parseBatchJob, parseBatchOutput } from "./responses/evaluations.ts";
import { knowledgeBaseSourceVersionSchema } from "./responses/resources/knowledge_base_sources.ts";
import type { KnowledgeBaseDetail as KnowledgeBase, KnowledgeBaseSummary as SdkKnowledgeBaseSummary } from "./responses/knowledge-bases.ts";
import type { ScopePath } from "./responses/resources/admin_scopes.ts";
import type { KnowledgeBaseSourceResponse as KnowledgeBaseSource } from '@es-agentflow/sdk';
import { scopedCoreSession } from './scoped-core-session.ts';
import { validateScopePath } from './scoped-sdk.ts';
import { parseKnowledgeBases } from './knowledge-bases.ts';
import type { KnowledgeBasesRepository, KnowledgeBaseSummary, KnowledgeBaseRecord } from './knowledge-bases.ts';
import { KnowledgeBaseCreationRejected } from './knowledge-base-creation.ts';

export interface SdkKnowledgeBasesOptions {
  client: WorkspaceSession;
  providerId: string;
  scope: ScopePath | null;
  fetch?: typeof fetch;
}
export function summarizeKnowledgeBase(row: SdkKnowledgeBaseSummary): KnowledgeBaseSummary {
  return { id: row.id, name: row.name, description: row.description ?? '', group: row.group ?? '',
    indexOperation: kbIndexOperation(row.source_type, row.vector_db_type),
    files: row.file_count, chunks: row.chunk_count, updatedAt: row.updated_at ?? '',
    status: row.processing_status ?? '', requires_refresh: row.requires_refresh,iconColor:row.icon_color,icon:row.icon };
}
export function mapKnowledgeBaseRecord(row: KnowledgeBase): KnowledgeBaseRecord {
  return { ...summarizeKnowledgeBase(row), pdfImagesSkipped:row.processing_stats.pdf_images_skipped === true, unreadableFiles:row.files_without_readable_content, requiresReindex: row.requires_reindex === true, chunkSize: row.chunk_size, vectorDatabase: row.vector_db_type, createdAt: row.created_at,
    visibility: row.is_public ? 'public' : 'private', agents: row.agents.map(agent=>agent.name||agent.id), processingStats: row.processing_stats ? {
      totalFiles: row.file_count, totalChunks: row.chunk_count,
      averageChunkSize: row.processing_stats.avg_chunk_size > 0 ? row.processing_stats.avg_chunk_size : null,
    } : null };
}
function sourceFile(source: KnowledgeBaseSource) {
  // This entire row, including its deletion version, comes from one source record.
  // Legacy aliases/paths must not describe a newer replacement with the same ID.
  const name = source.original_filename ?? source.document_id;
  return { ...parseKnowledgeBaseFile({
    document_id: source.document_id, source_generation: source.generation,
    filename: name, display_name: name, filepath: '', viewer_locator: null,
    media_type: source.media_type, size_bytes: source.size_bytes,
    file_type: name?.includes('.') ? name.split('.').at(-1) : null,
    chunk_count: source.chunk_count, created_at: source.created_at,
    last_modified: source.updated_at,
    processing_status: ['indexed', 'empty'].includes(source.state) ? 'completed' : source.state,
  }), source_generation: source.generation };
}
export function createSdkKnowledgeBasesRepository(options: SdkKnowledgeBasesOptions): KnowledgeBasesRepository {
  const scope = options.scope ? validateScopePath(options.scope, options.providerId) : null;
  const request = scopedCoreSession(options.client,scope,options.fetch);
  const batches = (signal:AbortSignal) => ({
    async retrieve(id:string) { return parseBatchJob((await getBatchStatusApiV1BatchesBatchIdGet({...request(signal)(), path:{batch_id:id}})).data); },
    async output(id:string, query:{limit:number}) { return parseBatchOutput((await getBatchOutputApiV1BatchesBatchIdOutputGet({...request(signal)(), path:{batch_id:id}, query:{format:'json',offset:0,...query}, parseAs:'json'})).data); },
  });
  const creationJobs=new Map<string,string>();
  return {
    mode: 'live',
    async host(signal) {
      signal.throwIfAborted();return { enabled: true, state: 'ready' };
    },
    async list({ include_unavailable, signal }) {
      const rows = await everyKnowledgeBase(request(signal), { include_unavailable });
      signal.throwIfAborted();return parseKnowledgeBases(rows.map(summarizeKnowledgeBase));
    },
    async retrieve(id, signal) { const row = parseKnowledgeBaseDetail((await getKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGet({...request(signal)(), path:{knowledge_base_id:id}})).data);signal.throwIfAborted();return mapKnowledgeBaseRecord(row); },
    async files(id, signal) {
      const fileRequest = request(signal);
      const {data} = await listKbFilesApiV1KnowledgeBasesKnowledgeBaseIdFilesGet({...fileRequest(), path:{knowledge_base_id:id}});
      if (!Array.isArray(data)) throw new Error('Invalid knowledge base file list.');
      const rows = data.map((observed:unknown) => {
        const row = parseKnowledgeBaseFile(observed);
        const version = knowledgeBaseSourceVersionSchema.safeParse(observed && typeof observed === 'object' && 'document_id' in observed && 'source_generation' in observed ? {document_id: observed.document_id, generation: observed.source_generation} : null);
        return {...row, source_generation: version.success && version.data.document_id === row.document_id ? version.data.generation : null};
      });
      const sources = new Map<string, KnowledgeBaseSource>();
      let versionsReadable = false;
      try {
        const inventory = await readKbSourceInventory(fileRequest,id);
        for (const source of inventory.sources) sources.set(source.document_id, source);
        versionsReadable = true;
      } catch {
        // Browsing remains available when source versions cannot be read; deletion
        // stays unavailable until a complete independent read supplies a generation.
        sources.clear();
      }
      signal.throwIfAborted();
      if (!versionsReadable) return rows.map(row => ({ ...row, source_generation: null }));
      const represented = new Set<string>();
      const files = rows.flatMap<Awaited<ReturnType<KnowledgeBasesRepository['files']>>[number] & {source_generation:string|null}>(row => {
        if (row.document_id) represented.add(row.document_id);
        // A file response that already contains its own version retains that exact
        // observation. A replacement between the two reads must still reject it.
        const version = knowledgeBaseSourceVersionSchema.safeParse({ document_id: row.document_id, generation: 'source_generation' in row ? row.source_generation : null });
        if (version.success) return [{ ...row, source_generation: version.data.generation }];
        const source = row.document_id ? sources.get(row.document_id) : undefined;
        if (source) return source.state === 'removed' ? [] : [sourceFile(source)];
        return [{ ...row, source_generation: null }];
      });
      for (const source of sources.values()) {
        if (!represented.has(source.document_id) && source.state !== 'removed') files.push(sourceFile(source));
      }
      return files;
    },
    async content(id, signal) { const page = parseKnowledgeBaseContentPage((await browseKbContentApiV1KnowledgeBasesKnowledgeBaseIdContentGet({...request(signal)(), path:{knowledge_base_id:id}, query:{page:1,page_size:20}})).data);signal.throwIfAborted();return page; },
    async document(id,locator,signal) {
      if (!locator.documentId) throw new Error("This document has no stable identity.");
      const result = await getDocumentViewerApiV1DocumentsViewerGet({...request(signal)(), query:{source:'knowledge_base', kb_id:id, document_id:locator.documentId}});
      signal.throwIfAborted();
      return parseDocumentContent(result.data);
    },
    async suggestSettings(source,signal) {
      const preview={suggest_settings:true};
      const response='files' in source
        ? await previewKnowledgeBaseApiV1KnowledgeBasesPreviewPost({...request(signal)(),body:{...preview,files:source.files.slice(0,3),max_chunks_per_file:3}})
        : await previewWebsiteKnowledgeBaseApiV1KnowledgeBasesWebsitePreviewPost({...request(signal)(),body:{...preview,website_url:source.url,max_crawl_depth:0,max_crawl_pages:1,max_chunks_per_page:3}});
      signal.throwIfAborted();
      return settingsPreview.parse(response.data).suggestions.settings;
    },
    async search(id,body,signal) {
      const result = await searchKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdSearchPost({...request(signal)(), path:{knowledge_base_id:id}, body});
      signal.throwIfAborted();
      return parseKBSearchResponse(result.data);
    },
    async creationOperations() { return false; },
    async create(payload,key,signal) {
      if(key)throw new KnowledgeBaseCreationRejected('This build uses batch receipts; an old idempotent creation cannot be resubmitted.');
      const options = payload.options;
      const fields = {
        ...options, description: options.description ?? '', group: options.group ?? 'Knowledge Bases',
        tags: options.tags?.join(','), multi_vector_fields: JSON.stringify(options.multi_vector_fields),
        default_field_alphas: JSON.stringify(options.default_field_alphas),
        enrichment_schema: options.enrichment_schema == null ? undefined : JSON.stringify(options.enrichment_schema),
        kb_metadata: options.kb_metadata == null ? undefined : JSON.stringify(options.kb_metadata),
      };
      const result = payload.source === 'files'
        ? await createKbFromFilesApiV1KnowledgeBasesPost({...request(signal)(),body:{...fields,files:payload.options.files}})
        : await createKbFromUrlApiV1KnowledgeBasesFromUrlPost({...request(signal)(),body:{...fields,
          website_url:payload.options.website_url,include_patterns:JSON.stringify(payload.options.include_patterns),
          exclude_patterns:JSON.stringify(payload.options.exclude_patterns)}});
      const receipt = parseKnowledgeBaseCreateJob(result.data);
      creationJobs.set(receipt.job_id,receipt.knowledge_base_id);
      return{id:receipt.knowledge_base_id,operation:{id:receipt.job_id,knowledge_base_id:receipt.knowledge_base_id,status:'accepted',progress_percent:null,safe_error:null}};
    },
    async operation(id,signal){const kbId=creationJobs.get(id);if(!kbId)throw Error('The original creation receipt is unavailable.');const batch=await batches(signal).retrieve(id);const config=batch.metadata?.config;if(batch.id!==id||!config||typeof config!=='object'||!('kb_id'in config)||config.kb_id!==kbId||!['kb_refresh','kb_reindex'].includes(String(batch.metadata?.operation)))throw Error('Creation job identity changed.');return{id,knowledge_base_id:kbId,status:batch.status,progress_percent:batch.progress?.percent??null,safe_error:batch.status==='failed'?{message:'Knowledge base creation failed.'}:null};},
    async refresh(id,operation,signal){return parseKnowledgeBaseRefreshJob((await indexRequests[operation]({...request(signal)(),path:{knowledge_base_id:id}})).data);},
    async refreshStatus(id,jobId,signal){return(await readKnowledgeBaseIndexJob(batches(signal),id,jobId)).job;},
    async delete(id,signal){await deleteKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdDelete({...request(signal)(),path:{knowledge_base_id:id}});},
    async upload(id,files,signal){return parseKnowledgeBaseDocumentJob((await uploadKbDocumentsApiV1KnowledgeBasesKnowledgeBaseIdDocumentsPost({...request(signal)(),path:{knowledge_base_id:id},body:{files}})).data);},
    async removeDocument(id,documentId,generation,signal){const version=knowledgeBaseSourceVersionSchema.parse({document_id:documentId,generation});
      await removeRetainedSourceApiV1KnowledgeBasesKnowledgeBaseIdSourcesDocumentIdDelete({...request(signal)(),path:{knowledge_base_id:id,document_id:version.document_id},query:{generation:version.generation}});},
  };
}
