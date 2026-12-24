import { assertOnlyKeys, type CatalogResourceSource, nullableDateField, nullableEnumField, nullableIntegerField, nullableRecordField, nullableStringField, parseJsonValue, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableNumberField, requireNullableStringField, requireNumberField, requireRecordArrayField, requireRecordField, requireStringArrayField, RESOURCE_SOURCES } from "./fields.ts";
import { asRecord, dateOrNull, type ExtensibleRecord, type JsonValue, numberDefault, optionalNumber, optionalString, requireString } from "./types.ts";
import { parseResourceAgentRef, type ResourceAgentRef } from "./agents.ts";

export type KnowledgeBaseIndexState = "empty" | "ready";

export interface KnowledgeBaseSummary {
  id: string;
  name: string;
  description: string | null;
  tags: string[];
  group: string | null;
  icon: string | null;
  icon_color: string | null;
  icon_variant: string | null;
  animation_type: string | null;
  source: CatalogResourceSource;
  source_type: string | null;
  source_paths: string[] | null;
  source_config: JsonValue;
  chunk_size: number | null;
  overlap_percentage: number | null;
  chunking_strategy: string | null;
  embedding_model: string | null;
  vector_db_type: string | null;
  enrichment_schema: JsonValue;
  enrichment_completed_at: string | null;
  contextual_model: string | null;
  contextual_mode: string | null;
  contextual_batch_size: number | null;
  context_max_chars: number | null;
  multi_vector_fields: JsonValue;
  default_title_alpha: number | null;
  default_field_alphas: JsonValue;
  reranker_model: string | null;
  reranker_top_n: number | null;
  processing_status: string | null;
  processing_error: string | null;
  requires_refresh: boolean;
  refresh_required_settings: string[];
  requires_reindex: boolean;
  searchable_index_fingerprint: string | null;
  searchable_index_version: JsonValue;

  index_state: KnowledgeBaseIndexState;
  file_count: number;
  chunk_count: number;
  document_count: number;
  is_public: boolean;
  available: boolean;
  editable: boolean;
  default_for_new_agent: boolean;
  agents: ResourceAgentRef[];
  created_by_user_id: string | null;
  created_at: string | null;
  updated_at: string | null;
  owner_scope: KnowledgeBaseOwnerScope | null;
  scope_relation: KnowledgeBaseScopeRelation;
}

export interface KnowledgeBaseDetail extends KnowledgeBaseSummary {
  files_without_readable_content: string[];
  processing_stats: KnowledgeBaseProcessingStats;
}

export interface KnowledgeBaseOwnerScope {
  provider: string;
  scope_type: string;
  scope_id: string;
}

export type KnowledgeBaseScopeRelation = import("@es-agentflow/sdk").KnowledgeBaseDetail["scope_relation"];

export const KNOWLEDGE_BASE_SCOPE_RELATIONS = Object.keys({
  tenant: true, local: true, inherited: true, out_of_scope: true,
} satisfies Record<KnowledgeBaseScopeRelation, true>) as KnowledgeBaseScopeRelation[];

export type KnowledgeBaseRefreshProgress = import("@es-agentflow/sdk").KnowledgeBaseRefreshProgress;

export type KnowledgeBaseRefreshResult = import("@es-agentflow/sdk").KnowledgeBaseRefreshResult;

export type KnowledgeBaseRefreshError = import("@es-agentflow/sdk").KnowledgeBaseRefreshError;

export interface KnowledgeBaseRefreshJobBase {
  job_id: string;
  kb_id: string;
  progress: KnowledgeBaseRefreshProgress;
  created_at: Date | null;
  started_at: Date | null;
  completed_at: Date | null;
}

export interface KnowledgeBaseRefreshPendingJob extends KnowledgeBaseRefreshJobBase {
  status: "queued" | "processing";
  result: null;
  error: null;
}

export interface KnowledgeBaseRefreshCompletedJob extends KnowledgeBaseRefreshJobBase {
  status: "completed";
  result: KnowledgeBaseRefreshResult;
  error: null;
}

export interface KnowledgeBaseRefreshFailedJob extends KnowledgeBaseRefreshJobBase {
  status: "failed" | "cancelled";
  result: null;
  error: KnowledgeBaseRefreshError;
}

export type KnowledgeBaseRefreshJob =
  | KnowledgeBaseRefreshPendingJob
  | KnowledgeBaseRefreshCompletedJob
  | KnowledgeBaseRefreshFailedJob;

export type KnowledgeBaseProcessingStats = import("@es-agentflow/sdk").KnowledgeBaseProcessingStats & { pdf_images_skipped?: boolean };

export type KnowledgeBaseScoreKind = "cosine_similarity" | "bm25" | "rrf";

export interface KBChunk {
  id: string;
  content: string;
  source_file: string;
  chunk_index: number;
  char_count: number;
  word_count: number;
  score: number | null;
  score_kind: KnowledgeBaseScoreKind | null;
  semantic_score: number | null;
  bm25_score: number | null;
  rrf_score: number | null;
  kb_id: string | null;
  document_id: string | null;
  citation_id: string | null;
  source: string | null;
  viewer_locator: KnowledgeBaseDocumentViewerLocator | null;
  metadata: Record<string, unknown>;
}

export type KnowledgeBaseContentFilter = import("@es-agentflow/sdk").KnowledgeBaseContentFilter;

export interface KnowledgeBaseContentPage {
  chunks: KBChunk[];
  total_chunks: number;
  page: number;
  page_size: number;
  total_pages: number;
  has_next: boolean;
  has_previous: boolean;
  filter: KnowledgeBaseContentFilter;
}

export interface KnowledgeBaseSearchMetadata {
  query: string;
  search_type: "semantic" | "keyword" | "hybrid";
  limit: number;
  similarity_threshold: number | null;
  score_kind: KnowledgeBaseScoreKind;
  threshold_applied_to: "all_results" | "semantic_branch" | "none";
  truncated: boolean | null;
  explanation: string;
  processing_time_ms: number | null;
  knowledge_bases_searched: string[];
  per_kb_limit: number | null;
  fusion_method: "reciprocal_rank_fusion" | null;
  advanced_features: Record<string, unknown> | null;
  errors: KnowledgeBaseSearchError[] | null;
  kb_timings: KnowledgeBaseSearchTiming[] | null;
}

export type KnowledgeBaseSearchError = import("@es-agentflow/sdk").KnowledgeBaseSearchErrorResponse;

export interface KnowledgeBaseSearchTiming {
  kb_name: string;
  duration_ms: number | null;
  result_count: number;
}

export interface KBSearchResponse {
  documents: KBChunk[];
  total_results: number;
  search_metadata: KnowledgeBaseSearchMetadata;
}

export type KnowledgeBaseCreateJob = import("@es-agentflow/sdk").KnowledgeBaseCreateJobResponse;

export interface KnowledgeBaseDocumentViewerLocator extends ExtensibleRecord {
  source: "knowledge_base";
  kb_id: string;
  document_id: string;
}

export interface KnowledgeBaseDocumentJob {
  kb_id: string;
  job_id: string;
  files_queued: number;
  status: string;
}

export interface KnowledgeBaseFile {
  document_id: string;
  filename: string;
  display_name: string;
  filepath: string;
  file_hash: string | null;
  s3_key: string | null;
  chunk_count: number;
  created_at: string | null;
  last_modified: string | null;
  processing_status: string;
  size_bytes: number | null;
  size_mb: number | null;
  file_type: string | null;
  media_type: string | null;
  source_type: string | null;
  viewer_locator: KnowledgeBaseDocumentViewerLocator | null;
}

export type AttachmentProcessingStatus = "processing" | "ready" | "unavailable";

export interface DocumentContent extends ExtensibleRecord {
  filename: string | null;
  file_path: string | null;
  content: string;
  size: number;
  last_modified: Date | null;
  file_type: string | null;
  encoding: string | null;
  summary: string | null;
  media_type: string | null;
  source_type: string | null;
  document_id: string | null;
  display_name: string | null;
  byte_size: number | null;
  viewer_locator: KnowledgeBaseDocumentViewerLocator | null;
  processing_status?: AttachmentProcessingStatus | null;
  processing_error_code?: string | null;
  processing_error?: string | null;
  content_preview_truncated?: boolean;
}

export function parseKnowledgeBaseSummary(value: unknown): KnowledgeBaseSummary {
  const raw = asRecord(value, "KnowledgeBaseSummary");
  const ownerScope = raw["owner_scope"];
  const sourcePaths = raw["source_paths"];
  return {
    id: requireString(raw, "id"),
    name: requireExactStringField(raw, "name"),
    description: nullableStringField(raw, "description"),
    tags: requireStringArrayField(raw, "tags"),
    group: requireNullableStringField(raw, "group"),
    icon: requireNullableStringField(raw, "icon"),
    icon_color: requireNullableStringField(raw, "icon_color"),
    icon_variant: requireNullableStringField(raw, "icon_variant"),
    animation_type: requireNullableStringField(raw, "animation_type"),
    source: requireEnumField(raw, "source", RESOURCE_SOURCES),
    source_type: requireNullableStringField(raw, "source_type"),
    source_paths: sourcePaths === null ? null : requireStringArrayField(raw, "source_paths"),
    source_config: parseJsonValue(raw["source_config"], "source_config"),
    chunk_size: requireNullableIntegerField(raw, "chunk_size"),
    overlap_percentage: requireNullableNumberField(raw, "overlap_percentage"),
    chunking_strategy: requireNullableStringField(raw, "chunking_strategy"),
    embedding_model: requireNullableStringField(raw, "embedding_model"),
    vector_db_type: requireNullableStringField(raw, "vector_db_type"),
    enrichment_schema: parseJsonValue(raw["enrichment_schema"], "enrichment_schema"),
    enrichment_completed_at: requireNullableStringField(raw, "enrichment_completed_at"),
    contextual_model: requireNullableStringField(raw, "contextual_model"),
    contextual_mode:
      raw["contextual_mode"] === undefined
        ? null
        : requireNullableStringField(raw, "contextual_mode"),
    contextual_batch_size: requireNullableIntegerField(raw, "contextual_batch_size"),
    context_max_chars: requireNullableIntegerField(raw, "context_max_chars"),
    multi_vector_fields: parseJsonValue(raw["multi_vector_fields"], "multi_vector_fields"),
    default_title_alpha: requireNullableNumberField(raw, "default_title_alpha"),
    default_field_alphas: parseJsonValue(raw["default_field_alphas"], "default_field_alphas"),
    reranker_model: requireNullableStringField(raw, "reranker_model"),
    reranker_top_n: requireNullableIntegerField(raw, "reranker_top_n"),
    processing_status: requireNullableStringField(raw, "processing_status"),
    processing_error: requireNullableStringField(raw, "processing_error"),
    requires_refresh: requireBooleanField(raw, "requires_refresh"),
    refresh_required_settings: requireStringArrayField(raw, "refresh_required_settings"),
    requires_reindex: requireBooleanField(raw, "requires_reindex"),
    searchable_index_fingerprint: requireNullableStringField(raw, "searchable_index_fingerprint"),
    searchable_index_version: parseJsonValue(
      raw["searchable_index_version"],
      "searchable_index_version",
    ),
    index_state: requireEnumField(raw, "index_state", ["empty", "ready"] as const),
    file_count: requireIntegerField(raw, "file_count", 0),
    chunk_count: requireIntegerField(raw, "chunk_count", 0),
    document_count: requireIntegerField(raw, "document_count", 0),
    is_public: requireBooleanField(raw, "is_public"),
    available: requireBooleanField(raw, "available"),
    editable: requireBooleanField(raw, "editable"),
    default_for_new_agent: requireBooleanField(raw, "default_for_new_agent"),
    agents: requireRecordArrayField(raw, "agents").map(parseResourceAgentRef),
    created_by_user_id: requireNullableStringField(raw, "created_by_user_id"),
    created_at: requireNullableStringField(raw, "created_at"),
    updated_at: requireNullableStringField(raw, "updated_at"),
    owner_scope: ownerScope === null ? null : parseKnowledgeBaseOwnerScope(ownerScope),
    scope_relation: requireEnumField(raw, "scope_relation", KNOWLEDGE_BASE_SCOPE_RELATIONS),
  };
}

export function parseKnowledgeBaseDetail(value: unknown): KnowledgeBaseDetail {
  const raw = asRecord(value, "KnowledgeBaseDetail");
  const stats = requireRecordField(raw, "processing_stats");
  return {
    ...parseKnowledgeBaseSummary(raw),
    files_without_readable_content: requireStringArrayField(raw, "files_without_readable_content"),
    processing_stats: {
      total_characters: requireIntegerField(stats, "total_characters", 0),
      total_words: requireIntegerField(stats, "total_words", 0),
      ...("pdf_images_skipped" in stats ? { pdf_images_skipped: requireBooleanField(stats, "pdf_images_skipped") } : {}),
      avg_chunk_size: requireNumberField(stats, "avg_chunk_size"),
    },
  };
}

export function parseKnowledgeBaseOwnerScope(value: unknown): KnowledgeBaseOwnerScope {
  const raw = asRecord(value, "KnowledgeBaseOwnerScope");
  assertOnlyKeys(raw, ["provider", "scope_type", "scope_id"], "KnowledgeBaseOwnerScope");
  return {
    provider: requireString(raw, "provider"),
    scope_type: requireString(raw, "scope_type"),
    scope_id: requireString(raw, "scope_id"),
  };
}

export function parseKnowledgeBaseRefreshJob(value: unknown): KnowledgeBaseRefreshJob {
  const raw = asRecord(value, "KnowledgeBaseRefreshJob");
  const status = requireEnumField(raw, "status", [
    "queued",
    "processing",
    "completed",
    "failed",
    "cancelled",
  ] as const);
  const progressRaw = requireRecordField(raw, "progress");
  const processed = requireIntegerField(progressRaw, "processed", 0);
  const total = requireIntegerField(progressRaw, "total", 0);
  const percent = requireNumberField(progressRaw, "percent");
  if (percent < 0 || percent > 100) {
    throw new TypeError("percent must be between 0 and 100");
  }
  const common = {
    job_id: requireString(raw, "job_id"),
    kb_id: requireString(raw, "kb_id"),
    progress: { processed, total, percent },
    created_at: nullableDateField(raw, "created_at"),
    started_at: nullableDateField(raw, "started_at"),
    completed_at: nullableDateField(raw, "completed_at"),
  };

  if (status === "queued" || status === "processing") {
    if (raw["result"] != null || raw["error"] != null) {
      throw new TypeError(`${status} refresh jobs require null result and error`);
    }
    return { ...common, status, result: null, error: null };
  }
  if (status === "completed") {
    if (raw["error"] != null) {
      throw new TypeError("completed refresh jobs require a null error");
    }
    const resultRaw = requireRecordField(raw, "result");
    return {
      ...common,
      status,
      result: {
        documents_indexed: requireIntegerField(resultRaw, "documents_indexed", 0),
        chunks_indexed: requireIntegerField(resultRaw, "chunks_indexed", 0),
      },
      error: null,
    };
  }
  if (raw["result"] != null) {
    throw new TypeError(`${status} refresh jobs require a null result`);
  }
  const errorRaw = requireRecordField(raw, "error");
  return {
    ...common,
    status,
    result: null,
    error: {
      code: requireEnumField(errorRaw, "code", [
        "refresh_failed",
        "refresh_cancelled",
        "reindex_failed",
        "reindex_cancelled",
      ] as const),
      message: requireString(errorRaw, "message"),
    },
  };
}

export const KNOWLEDGE_BASE_SCORE_KINDS = ["cosine_similarity", "bm25", "rrf"] as const;

export function parseKBChunk(value: unknown): KBChunk {
  const raw = asRecord(value, "KBChunk");
  return {
    id: requireString(raw, "id"),
    content: requireExactStringField(raw, "content"),
    source_file: requireExactStringField(raw, "source_file"),
    chunk_index: requireIntegerField(raw, "chunk_index"),
    char_count: requireIntegerField(raw, "char_count", 0),
    word_count: requireIntegerField(raw, "word_count", 0),
    score: nullableNumberField(raw, "score"),
    score_kind: nullableEnumField(raw, "score_kind", KNOWLEDGE_BASE_SCORE_KINDS),
    semantic_score: nullableNumberField(raw, "semantic_score"),
    bm25_score: nullableNumberField(raw, "bm25_score"),
    rrf_score: nullableNumberField(raw, "rrf_score"),
    kb_id: nullableStringField(raw, "kb_id"),
    document_id: nullableStringField(raw, "document_id"),
    citation_id: nullableStringField(raw, "citation_id"),
    source: nullableStringField(raw, "source"),
    viewer_locator: parseKnowledgeBaseDocumentViewerLocator(raw["viewer_locator"]),
    metadata: requireRecordField(raw, "metadata"),
  };
}

export function parseKnowledgeBaseContentPage(value: unknown): KnowledgeBaseContentPage {
  const raw = asRecord(value, "KnowledgeBaseContentPage");
  const filter = requireRecordField(raw, "filter");
  assertOnlyKeys(filter, ["source_file"], "KnowledgeBaseContentFilter");
  return {
    chunks: requireRecordArrayField(raw, "chunks").map(parseKBChunk),
    total_chunks: requireIntegerField(raw, "total_chunks", 0),
    page: raw["page"] === undefined ? 1 : requireIntegerField(raw, "page", 1),
    page_size: requireIntegerField(raw, "page_size", 1),
    total_pages: requireIntegerField(raw, "total_pages", 0),
    has_next: requireBooleanField(raw, "has_next"),
    has_previous: requireBooleanField(raw, "has_previous"),
    filter: { source_file: requireNullableStringField(filter, "source_file") },
  };
}

export function parseKBSearchResponse(value: unknown): KBSearchResponse {
  const raw = asRecord(value, "KBSearchResponse");
  const metadata = requireRecordField(raw, "search_metadata");
  const searched = metadata["knowledge_bases_searched"];
  const errors = metadata["errors"];
  const timings = metadata["kb_timings"];
  return {
    documents: requireRecordArrayField(raw, "documents").map(parseKBChunk),
    total_results: requireIntegerField(raw, "total_results", 0),
    search_metadata: {
      query: requireExactStringField(metadata, "query"),
      search_type: requireEnumField(metadata, "search_type", [
        "semantic",
        "keyword",
        "hybrid",
      ] as const),
      limit: requireIntegerField(metadata, "limit", 1),
      similarity_threshold: requireNullableNumberField(metadata, "similarity_threshold"),
      score_kind: requireEnumField(metadata, "score_kind", KNOWLEDGE_BASE_SCORE_KINDS),
      threshold_applied_to: requireEnumField(metadata, "threshold_applied_to", [
        "all_results",
        "semantic_branch",
        "none",
      ] as const),
      truncated: metadata["truncated"] == null ? null : requireBooleanField(metadata, "truncated"),
      explanation: requireExactStringField(metadata, "explanation"),
      processing_time_ms: nullableNumberField(metadata, "processing_time_ms"),
      knowledge_bases_searched:
        searched === undefined ? [] : requireStringArrayField(metadata, "knowledge_bases_searched"),
      per_kb_limit: nullableIntegerField(metadata, "per_kb_limit"),
      fusion_method: nullableEnumField(metadata, "fusion_method", [
        "reciprocal_rank_fusion",
      ] as const),
      advanced_features: nullableRecordField(metadata, "advanced_features"),
      errors:
        errors === undefined || errors === null
          ? null
          : requireRecordArrayField(metadata, "errors").map((error) => ({
              kb_id: requireString(error, "kb_id"),
              kb_name: requireExactStringField(error, "kb_name"),
              error: requireExactStringField(error, "error"),
              message: requireExactStringField(error, "message"),
            })),
      kb_timings:
        timings === undefined || timings === null
          ? null
          : requireRecordArrayField(metadata, "kb_timings").map((timing) => ({
              kb_name: requireExactStringField(timing, "kb_name"),
              duration_ms: requireNullableNumberField(timing, "duration_ms"),
              result_count: requireIntegerField(timing, "result_count", 0),
            })),
    },
  };
}

export function parseKnowledgeBaseCreateJob(value: unknown): KnowledgeBaseCreateJob {
  const raw = asRecord(value, "KnowledgeBaseCreateJob");
  return {
    knowledge_base_id: requireString(raw, "knowledge_base_id"),
    job_id: requireString(raw, "job_id"),
  };
}

export function parseKnowledgeBaseDocumentViewerLocator(
  value: unknown,
): KnowledgeBaseDocumentViewerLocator | null {
  if (value === undefined || value === null) return null;
  const raw: Record<string, unknown> = { source: "knowledge_base", ...asRecord(value, "KnowledgeBaseDocumentViewerLocator") };
  if (raw["source"] !== "knowledge_base") {
    throw new TypeError("KnowledgeBaseDocumentViewerLocator.source must be knowledge_base");
  }
  return {
    ...raw,
    source: "knowledge_base",
    kb_id: requireString(raw, "kb_id"),
    document_id: requireString(raw, "document_id"),
  };
}

export function parseKnowledgeBaseDocumentJob(value: unknown): KnowledgeBaseDocumentJob {
  const raw = asRecord(value, "KnowledgeBaseDocumentJob");
  return {
    kb_id: requireString(raw, "kb_id"),
    job_id: requireString(raw, "job_id"),
    files_queued: requireIntegerField(raw, "files_queued", 0),
    status: requireString(raw, "status"),
  };
}

export function parseKnowledgeBaseFile(value: unknown): KnowledgeBaseFile {
  const raw: Record<string, unknown> = { chunk_count: 0, processing_status: "processed", ...asRecord(value, "KnowledgeBaseFile") };
  return {
    document_id: requireString(raw, "document_id"),
    filename: requireExactStringField(raw, "filename"),
    display_name: requireExactStringField(raw, "display_name"),
    filepath: requireExactStringField(raw, "filepath"),
    file_hash: nullableStringField(raw, "file_hash"),
    s3_key: nullableStringField(raw, "s3_key"),
    chunk_count: requireIntegerField(raw, "chunk_count", 0),
    created_at: nullableStringField(raw, "created_at"),
    last_modified: nullableStringField(raw, "last_modified"),
    processing_status: requireString(raw, "processing_status"),
    size_bytes: nullableIntegerField(raw, "size_bytes", 0),
    size_mb: nullableNumberField(raw, "size_mb", 0),
    file_type: nullableStringField(raw, "file_type"),
    media_type: nullableStringField(raw, "media_type"),
    source_type: nullableStringField(raw, "source_type"),
    viewer_locator: parseKnowledgeBaseDocumentViewerLocator(raw["viewer_locator"]),
  };
}

export function parseDocumentContent(value: unknown): DocumentContent {
  const raw = asRecord(value, "DocumentContent");
  return {
    ...raw,
    filename: nullableStringField(raw, "filename"),
    file_path: optionalString(raw["file_path"]),
    content: requireString(raw, "content"),
    size: numberDefault(raw["size"], 0),
    last_modified: dateOrNull(raw["last_modified"]),
    file_type: optionalString(raw["file_type"]),
    encoding: optionalString(raw["encoding"]),
    summary: optionalString(raw["summary"]),
    media_type: optionalString(raw["media_type"]),
    source_type: optionalString(raw["source_type"]),
    document_id: optionalString(raw["document_id"]),
    display_name: optionalString(raw["display_name"]),
    byte_size: optionalNumber(raw["byte_size"]),
    viewer_locator:
      raw["viewer_locator"] === null || raw["viewer_locator"] === undefined
        ? null
        : parseKnowledgeBaseDocumentViewerLocator(raw["viewer_locator"]),
  };
}

export function requireNullableIntegerField(record: Record<string, unknown>, key: string): number | null {
  const value = record[key];
  if (value !== null && (typeof value !== "number" || !Number.isInteger(value) || value < 0)) {
    throw new TypeError(`${key} must be a non-negative integer or null`);
  }
  return value;
}

export function nullableNumberField(
  record: Record<string, unknown>,
  key: string,
  minimum?: number,
): number | null {
  const value = record[key];
  if (value === undefined || value === null) {
    return null;
  }
  if (
    typeof value !== "number" ||
    !Number.isFinite(value) ||
    (minimum !== undefined && value < minimum)
  ) {
    throw new TypeError(
      minimum === undefined
        ? `${key} must be a finite number`
        : `${key} must be a finite number greater than or equal to ${minimum}`,
    );
  }
  return value;
}

export interface KBRetrievalOptions {
  enable_hyde?: boolean;
  enable_query_rewrite?: boolean;
  limit?: number;
  neighboring_chunks_count?: number;
  query_count?: number;
  search_type?: "semantic" | "hybrid" | "keyword";
}

export function parseKBRetrievalOptions(value: unknown): KBRetrievalOptions {
  const raw = asRecord(value, "KBRetrievalOptions");
  assertOnlyKeys(
    raw,
    [
      "enable_hyde",
      "enable_query_rewrite",
      "limit",
      "neighboring_chunks_count",
      "query_count",
      "search_type",
    ],
    "KBRetrievalOptions",
  );
  if (raw["limit"] !== undefined && requireIntegerField(raw, "limit") > 20)
    throw new TypeError("limit exceeds 20");
  if (
    raw["neighboring_chunks_count"] !== undefined &&
    requireIntegerField(raw, "neighboring_chunks_count") > 10
  )
    throw new TypeError("neighboring_chunks_count exceeds 10");
  if (raw["query_count"] !== undefined && requireIntegerField(raw, "query_count") > 5)
    throw new TypeError("query_count exceeds 5");
  return {
    ...(raw["enable_hyde"] === undefined
      ? {}
      : { enable_hyde: requireBooleanField(raw, "enable_hyde") }),
    ...(raw["enable_query_rewrite"] !== undefined
      ? { enable_query_rewrite: requireBooleanField(raw, "enable_query_rewrite") }
      : {}),
    ...(raw["limit"] !== undefined ? { limit: requireIntegerField(raw, "limit", 1) } : {}),
    ...(raw["neighboring_chunks_count"] !== undefined
      ? { neighboring_chunks_count: requireIntegerField(raw, "neighboring_chunks_count", 0) }
      : {}),
    ...(raw["query_count"] !== undefined
      ? { query_count: requireIntegerField(raw, "query_count", 1) }
      : {}),
    ...(raw["search_type"] !== undefined
      ? {
          search_type: requireEnumField(raw, "search_type", [
            "semantic",
            "hybrid",
            "keyword",
          ] as const),
        }
      : {}),
  };
}
