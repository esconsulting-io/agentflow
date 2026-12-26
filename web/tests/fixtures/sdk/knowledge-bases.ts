import {kbFileWire,kbChunkWire,knowledgeBaseWire as currentBaseWire} from '../sdk3-contract.ts';
// Synthetic Core wire handlers: the Knowledge Bases pages (create, operations, sources, documents, search,
// refresh, document viewer). Ported from main's single-file fixture when it was merged with the per-domain
// fixture; the catalog list itself (GET /knowledge-bases) stays in the resources domain and applies
// `knowledgeBaseVisible` from here. Never connected-data evidence.
import type { WireCall, WireDomain } from "./types.ts";
import type { WireState } from "./state.ts";
import { productId } from "./state.ts";

function createKnowledgeBaseWire(state: WireState) {
  return {
    /** The same rows the resources domain lists for agent assignment. */
    knowledgeBases: state.catalogs.knowledgeBases,
    knowledgeBaseFiles: new Map<string, Record<string, unknown>[]>(),
    knowledgeBaseContents: new Map<string, Record<string, unknown>>(),
    knowledgeBaseDocuments: new Map<string, Record<string, unknown>>(),
    knowledgeBaseSearchResults: new Map<string, Record<string, unknown>[]>(),
    knowledgeBaseSearchMetadata: new Map<string, Record<string, unknown>>(),
    knowledgeBaseOperations: new Map<string, Record<string, unknown>>(),
    knowledgeBaseRefreshJobs: new Map<string, Record<string, unknown>>(),
    knowledgeBaseReceipts: new Map<string, Record<string, unknown>>(),
    hiddenKnowledgeBases: new Set<string>(),
    knowledgeBaseScopes: new Map<string, string>(),
    creation: { operations: false as boolean | undefined, result: "ready" as "ready" | "pending" | "operation" | "no-id", loseResponse: false },
    creationSerial: 0,
  };
}
export type KnowledgeBaseWire = ReturnType<typeof createKnowledgeBaseWire>;
const wires = new WeakMap<WireState, KnowledgeBaseWire>();
export function knowledgeBaseWire(state: WireState) {
  if (!wires.has(state)) wires.set(state, createKnowledgeBaseWire(state));
  return wires.get(state)!;
}
const scopeOf = (call: WireCall) => call.headers.get("x-agentflow-scope-path") ?? "tenant";
/** A created knowledge base is listed only in the scope that created it, and not while its creation is pending. */
export function knowledgeBaseVisible(state: WireState, call: WireCall, row: Record<string, unknown>) {
  const wire = knowledgeBaseWire(state), id = String(row.id);
  return !wire.hiddenKnowledgeBases.has(id) && (!wire.knowledgeBaseScopes.has(id) || wire.knowledgeBaseScopes.get(id) === scopeOf(call));
}

function contentPage(value:Record<string,unknown>|undefined){const page=value??{},pagination=page.pagination as Record<string,unknown>|undefined;const chunks=(page.chunks??(Array.isArray(page.rows)?page.rows.map((row,index)=>({id:'flat-'+index,content:JSON.stringify(row,null,2)})):[]))as Record<string,unknown>[];return{total_chunks:chunks.length,page:1,page_size:20,total_pages:chunks.length?1:0,has_next:false,has_previous:false,filter:{source_file:null},...page,...pagination,chunks:chunks.map(kbChunkWire)};}
export const knowledgeBasesDomain: WireDomain = {
  name: "knowledge-bases",
  handle(request) {
    const { path, method, url, body, call, state } = request;
    const wire = knowledgeBaseWire(state), { knowledgeBases, knowledgeBaseFiles, creation } = wire;
    const reply = (value: unknown) => request.reply(value&&typeof value==="object"&&"id"in value&&"file_count"in value?currentBaseWire(value as Record<string,unknown>):value);
    const missing = () => Response.json({ detail: "Not found" }, { status: 404 });
    if (path === "/api/v1/documents/viewer") {
      const key = JSON.stringify([url.searchParams.get("kb_id"), url.searchParams.get("document_id") || url.searchParams.get("file_path")]);
      const document = wire.knowledgeBaseDocuments.get(key);return document ? reply(document) : missing();
    }
    if (path === "/api/v1/knowledge-bases/capabilities") return reply({ features: creation.operations === undefined ? {} : { creation_operations: creation.operations } });
    if (["/api/v1/knowledge-bases", "/api/v1/knowledge-bases/from-url"].includes(path) && method === "POST") {
      const key = call.headers.get("idempotency-key");
      if (key && wire.knowledgeBaseReceipts.has(key)) return reply(wire.knowledgeBaseReceipts.get(key));
      const serial = ++wire.creationSerial, id = `90000000-0000-4000-8000-${String(100 + serial).padStart(12, "0")}`;
      const row = { id, name: body.name, description: body.description ?? "", group: body.group ?? "", icon: body.icon, icon_color: body.icon_color, file_count: 0, chunk_count: 0, updated_at: "2026-11-13T00:00:00Z", processing_status: "processing", requires_refresh: false, chunk_size: Number(body.chunk_size ?? 1200), vector_db_type: body.vector_db_type ?? "pgvector", is_public: false, agents: [] };
      if (creation.result !== "operation" && creation.result !== "no-id") { knowledgeBases.push(row);wire.knowledgeBaseScopes.set(id, scopeOf(call)); }
      if (creation.result === "pending") { wire.hiddenKnowledgeBases.add(id);request.failures.set(`GET /api/v1/knowledge-bases/${id}`, 404); }
      const result={knowledge_base_id:creation.result==="no-id"?"":id,job_id:`creation-${serial}`};
      wire.knowledgeBaseOperations.set(result.job_id,{id:result.job_id,status:'queued',progress:{processed:0,total:1,percent:0},created_by_user_id:'sdk-user',created_at:'2026-11-13T00:00:00Z',started_at:null,completed_at:null,error:null,failed_items:null,empty_items:null,indexed_items:null,metadata:{operation:'kb_refresh',config:{kb_id:id}}});
      return reply(result);
    }
    const batchPath=path.match(/^\/api\/v1\/batches\/([^/]+)(\/output)?$/);
    if(batchPath&&method==='GET'){const jobId=batchPath[1]!,creationBatch=wire.knowledgeBaseOperations.get(jobId),job=[...wire.knowledgeBaseRefreshJobs.values()].find(row=>row.job_id===jobId);if(creationBatch)return reply(creationBatch);if(!job)return missing();if(batchPath[2])return reply({id:jobId,status:job.status,results:job.result?[{result:job.result}]:[],total:job.result?1:0,limit:1,offset:0,has_more:false,next_offset:null});return reply({id:jobId,status:job.status,progress:job.progress,created_by_user_id:'sdk-user',created_at:job.created_at,started_at:job.started_at,completed_at:job.completed_at,error:null,failed_items:null,empty_items:null,indexed_items:null,metadata:{operation:jobId.startsWith('reindex-')?'kb_reindex':'kb_refresh',config:{kb_id:job.kb_id}}});}

    const searchKb = path.match(/^\/api\/v1\/knowledge-bases\/([^/]+)\/search$/);
    if (searchKb && method === "POST") {
      const kbId = searchKb[1]!, documents = (wire.knowledgeBaseSearchResults.get(kbId) ?? []).slice(0, typeof body.limit === "number" ? body.limit : 5), type = body.search_type ?? "hybrid";
      return reply({ documents:documents.map(kbChunkWire), total_results: documents.length, search_metadata: { query: body.query, search_type: type, limit: body.limit ?? 5, similarity_threshold: body.similarity_threshold ?? null, score_kind: type === "keyword" ? "bm25" : type === "semantic" ? "cosine_similarity" : "rrf", threshold_applied_to: type === "keyword" ? "none" : type === "semantic" ? "all_results" : "semantic_branch", explanation: "Returned by the synthetic retrieval boundary.", knowledge_bases_searched: [kbId], errors: null, ...wire.knowledgeBaseSearchMetadata.get(kbId) } });
    }
    const sources = path.match(/^\/api\/v1\/knowledge-bases\/([^/]+)\/sources(?:\/([^/]+))?$/);
    if (sources) {
      const kbId = sources[1]!, row = knowledgeBases.find(row => row.id === kbId);if (!row) return missing();
      const saved = knowledgeBaseFiles.get(kbId) ?? [];
      const generation = (file: Record<string, unknown>) => file.source_generation ?? "90000000-0000-4000-8000-000000000001";
      if (method === "GET") {
        const rows = saved.filter(file => file.document_id && file.source_generation !== null).map(file => ({ document_id: file.document_id, generation: generation(file), original_filename: file.filename ?? null, media_type: file.media_type ?? null, size_bytes: file.size_bytes ?? null, state: file.processing_status === "processing" ? "processing" : "indexed", published_generation: generation(file), chunk_count: file.chunk_count ?? 0, created_at: "2026-11-13T00:00:00Z", updated_at: "2026-11-13T00:00:00Z" }));
        return reply({ kb_id: kbId, sources: rows, total_count: rows.length, processing_count: rows.filter(row => row.state === "processing").length, has_more: false, next_cursor: null });
      }
      if (method === "DELETE") {
        const index = saved.findIndex(file => file.document_id === sources[2]);if (index < 0) return missing();
        if (generation(saved[index]!) !== url.searchParams.get("generation")) return Response.json({ detail: "Source generation changed" }, { status: 409 });
        saved.splice(index, 1);row.file_count = saved.length;
        return request.empty();
      }
    }
    const documents = path.match(/^\/api\/v1\/knowledge-bases\/([^/]+)\/documents(?:\/([^/]+))?$/);
    if (documents) {
      const kbId = documents[1]!, row = knowledgeBases.find(row => row.id === kbId);if (!row) return missing();
      const saved = knowledgeBaseFiles.get(kbId) ?? [];
      if (method === "POST") {
        const incoming = (Array.isArray(body.files) ? body.files : [body.files]) as File[], jobId = `upload-${++wire.creationSerial}`;
        incoming.forEach((file, index) => saved.push({ filename: file.name, display_name: null, filepath: `uploads/${file.name}`, document_id: `${jobId}-document-${index}`, size_bytes: file.size, chunk_count: 0, file_type: file.name.split(".").at(-1), media_type: file.type, processing_status: "processing", last_modified: "2026-11-13T00:00:00Z" }));
        knowledgeBaseFiles.set(kbId, saved);row.file_count = saved.length;return reply({ kb_id: kbId, job_id: jobId, files_queued: incoming.length, status: "queued" });
      }
      if (method === "DELETE") {
        const index = saved.findIndex(file => file.document_id === documents[2]);if (index < 0) return missing();saved.splice(index, 1);row.file_count = saved.length;return request.empty();
      }
    }
    const refresh = path.match(/^\/api\/v1\/knowledge-bases\/([^/]+)\/(refresh|reindex)(?:\/([^/]+))?$/);
    if (refresh) {
      if (method === "POST") { const job = { job_id: `${refresh[2]}-${refresh[1]}`, kb_id: refresh[1], status: "queued", progress: { processed: 0, total: 2, percent: 0 }, result: null, error: null, created_at: "2026-11-13T00:00:00Z", started_at: null, completed_at: null };wire.knowledgeBaseRefreshJobs.set(refresh[1]!, job);return reply(job); }
      const job = wire.knowledgeBaseRefreshJobs.get(refresh[1]!);return job ? reply(job) : missing();
    }
    const removeKb = path.match(/^\/api\/v1\/knowledge-bases\/([^/]+)$/);
    if (removeKb && method === "DELETE") { const index = knowledgeBases.findIndex(row => row.id === removeKb[1]);if (index < 0) return missing();knowledgeBases.splice(index, 1);return request.empty(); }
    const kbRead = path.match(/^\/api\/v1\/knowledge-bases\/([^/]+)(?:\/(files|content))?$/);
    if (kbRead && method === "GET") {
      const row = knowledgeBases.find(row => row.id === kbRead[1]);if (!row || wire.knowledgeBaseScopes.has(kbRead[1]!) && wire.knowledgeBaseScopes.get(kbRead[1]!) !== scopeOf(call)) return missing();
      if(kbRead[2]==="content"&&wire.knowledgeBaseContents.get(kbRead[1]!)?.error)return request.fail(400,String(wire.knowledgeBaseContents.get(kbRead[1]!)!.error));
      return reply(kbRead[2] === "files" ? (knowledgeBaseFiles.get(kbRead[1]!) ?? []).map(kbFileWire) : kbRead[2] === "content" ? contentPage(wire.knowledgeBaseContents.get(kbRead[1]!)) : row);
    }
    return undefined;
  },
};
