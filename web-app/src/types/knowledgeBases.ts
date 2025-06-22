// Knowledge Base Types for Frontend
// These match the Pydantic models from our backend API

export enum SearchType {
  SEMANTIC = "semantic",
  KEYWORD = "keyword", 
  HYBRID = "hybrid"
}

export interface KnowledgeBaseMetadata {
  id: string
  name: string
  description?: string
  search_type: SearchType
  top_k: number
  similarity_threshold: number
  group?: string
  icon?: string
  agent_access: string[]
  file_count: number
  chunk_count: number
  created_at: string
  updated_at: string
  enable_query_rewrite?: boolean
  enable_query_expansion?: boolean
  enable_hyde?: boolean
  enable_surrounding_chunks?: boolean
}

export interface FileMetadata {
  filename: string
  filepath: string
  size_bytes: number
  size_mb: number
  file_type: string
  chunk_count: number
  last_modified: string
  processing_status: "pending" | "processing" | "processed" | "failed" | "error"
}

export interface DocumentChunk {
  id: string
  content: string
  metadata: Record<string, any>
  source_file: string
  chunk_index: number
  char_count: number
  word_count: number
}

export interface SearchResult {
  chunk: DocumentChunk
  score: number
  explanation?: string
}

export interface KnowledgeBaseSearchRequest {
  query: string
  search_type?: SearchType
  top_k?: number
  similarity_threshold?: number
}

export interface KnowledgeBaseSearchResponse {
  results: SearchResult[]
  total_results: number
  search_metadata: {
    query: string
    search_type: SearchType
    top_k: number
    similarity_threshold: number
    processing_time_ms: number
  }
}

export interface CreateKnowledgeBaseRequest {
  name: string
  description?: string
  search_type?: SearchType
  top_k?: number
  similarity_threshold?: number
  group?: string
  icon?: string
  files: File[]
  enable_query_rewrite?: boolean
  enable_query_expansion?: boolean
  enable_hyde?: boolean
  enable_surrounding_chunks?: boolean
}

export interface UpdateKnowledgeBaseRequest {
  name?: string
  description?: string
  search_type?: SearchType
  top_k?: number
  similarity_threshold?: number
  group?: string
  icon?: string
  enable_query_rewrite?: boolean
  enable_query_expansion?: boolean
  enable_hyde?: boolean
  enable_surrounding_chunks?: boolean
}

export interface KnowledgeBaseDetailResponse extends KnowledgeBaseMetadata {
  agents_using: string[]
  processing_stats: {
    total_files: number
    total_chunks: number
    total_characters: number
    total_words: number
    avg_chunk_size: number
  }
}

export interface ContentBrowseRequest {
  page?: number
  page_size?: number
  search?: string
  source_file?: string
}

export interface ContentBrowseResponse {
  chunks: DocumentChunk[]
  total_chunks: number
  page: number
  page_size: number
  total_pages: number
  has_next: boolean
  has_previous: boolean
} 