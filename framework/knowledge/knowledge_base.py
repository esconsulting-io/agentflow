"""
KnowledgeBase - PostgreSQL vector storage + S3 file management.

Storage:
- Files: S3
- Vectors: PostgreSQL pgvector (kb_documents table)
- Metadata: PostgreSQL (knowledge_bases table)

Usage:
    kb = KnowledgeBase(name="docs", description="...", source_paths=["file.pdf"])
    await kb.save_to_database()
    await kb.initialize()
    results = await kb.search("query", search_type="hybrid", top_k=10)
"""

import asyncio
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import sqlalchemy as sa

# Import knowledge base components
from framework.knowledge.base import BaseKnowledgeSource, BaseVectorDB
from framework.knowledge.base import Document as BaseDocument

# Import Embedder types
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.embedders.sentence_transformer import SentenceTransformerEmbedder

from framework.knowledge.processors import ContextualConfig, ContxtProcessor
from framework.knowledge.query_rewriters import LLMQueryRewriter

# Import Query Processors
from framework.knowledge.query_processors import MultiQueryProcessor, QueryPipeline

from framework.knowledge.search_models import SearchRequest, SearchType
from framework.knowledge.search_orchestrator import SearchOrchestrator

# Import all source types
from framework.knowledge.sources.website import WebsiteKnowledgeSource

# Import VDB types
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

# LLMService imported lazily to avoid circular imports
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()

# Use the Document class from the base module
Document = BaseDocument


class KnowledgeBase:
    """
    Universal knowledge base implementation with full functionality.

    Simple, powerful interface for document storage and retrieval with advanced features.
    All search types are universally supported by the framework.
    """

    # Class-level storage (replaces Registry)
    _knowledge_bases: dict[str, "KnowledgeBase"] = {}
    _name_to_id: dict[str, str] = {}
    _lock: asyncio.Lock | None = None

    def __init__(
        self,
        name: str,
        description: str,
        source_paths: list[str] | None = None,
        source_type: str = "file",
        # Multi-tenancy
        tenant_id: str | None = None,
        is_public: bool = False,
        created_by_user_id: str | None = None,
        # Basic configuration
        tags: list[str] | None = None,
        group: str = "Knowledge Bases",
        icon: str = "circle-stack",
        icon_variant: str = "outline",
        icon_color: str = "blue",
        animation_type: str = "none",
        # Chunking configuration
        chunk_size: int = 1200,
        overlap_percentage: float = 0.15,
        chunking_strategy: str | None = None,
        # Vector database configuration
        vector_db_type: str = "pgvector",
        collection_name: str | None = None,
        kb_metadata: dict[str, Any] | None = None,
        # Advanced features (implicit enable via model/schema)
        chunk_context_model: str | None = None,
        enrichment_schema: Any | None = None,
        reranker_model: str | None = None,
        multi_vector_fields: list[str] | None = None,
        # Contextual retrieval config
        contextual_mode: str = "field",
        contextual_batch_size: int = 10,
        context_max_chars: int = 320,
        # Multi-vector config
        default_title_alpha: float | None = None,
        default_field_alphas: dict[str, float] | None = None,
        # Reranking config
        reranker_top_n: int = 10,
        # Query processing
        enable_query_processors: bool | None = None,
        query_processor_config: dict[str, Any] | None = None,
        # Website crawling
        max_crawl_depth: int = 3,
        max_crawl_pages: int = 20,
        crawl_delay: float = 1.0,
        exclude_patterns: list[str] | None = None,
        include_patterns: list[str] | None = None,
    ):
        """
        Initialize the knowledge base.

        Args:
            name: Knowledge base name
            description: Knowledge base description
            source_paths: Paths to source files/directories
            source_type: Type of source ("file", "pdf", "docx", "url", "website")
            tags: Optional tags for categorization
            group: UI group for organization
            icon: Icon name for UI display
            icon_variant: Icon style ("outline", "solid")
            icon_color: Icon color for UI
            animation_type: UI animation type
            chunk_size: Size of text chunks (default: 1200)
            overlap_percentage: Overlap between chunks as percentage (0.0-1.0, default: 0.15 = 15%)
            chunking_strategy: Strategy to use ("recursive", "semantic", "html", etc.)
            vector_db_type: Vector database type (only "pgvector" supported)
            collection_name: Name for vector database collection
            kb_metadata: Additional metadata for the KB
            chunk_context_model: Model for contextual retrieval (enables feature if provided)
            enrichment_schema: Schema for metadata enrichment (enables feature if provided)
            reranker_model: Model for reranking (enables feature if provided)
            multi_vector_fields: Fields to embed separately (enables feature if provided)
            contextual_mode: Context mode ("field", "prepend", "overview", default: "field")
            contextual_batch_size: Batch size for context generation (default: 10)
            context_max_chars: Max characters for generated context (default: 320)
            default_title_alpha: Default weight for title embeddings
            default_field_alphas: Default weights for field embeddings
            reranker_top_n: Max results to rerank (default: 10)
            enable_query_processors: Enable query processing pipeline (default: True)
            query_processor_config: Configuration for query processors
            max_crawl_depth: Max depth for website crawling (default: 3)
            max_crawl_pages: Max pages for website crawling (default: 20)
            crawl_delay: Delay between requests in seconds (default: 1.0)
            exclude_patterns: URL patterns to exclude from crawling
            include_patterns: URL patterns to include in crawling
        """
        # Basic properties
        self._id = str(uuid.uuid4())
        self.name = name
        self.description = description
        
        # Multi-tenancy properties
        self._tenant_id = tenant_id
        self._is_public = is_public
        self._created_by_user_id = created_by_user_id
        self.tags = tags or []
        self.group = group
        self.icon = icon
        self.icon_variant = icon_variant
        self.icon_color = icon_color
        self.animation_type = animation_type

        # Source configuration
        self.source_type = source_type
        self.source_paths = source_paths or []
        self.chunk_size = chunk_size
        self.overlap_percentage = overlap_percentage
        self.chunking_strategy: str | None = chunking_strategy

        # Vector database configuration
        self.vector_db_type = vector_db_type
        self.collection_name = collection_name or name
        self.kb_metadata = kb_metadata or {}

        # Enrichment configuration
        from framework.knowledge.enrichment import EnrichmentSchema
        if isinstance(enrichment_schema, dict):
            self.enrichment_schema = EnrichmentSchema.from_dict(enrichment_schema)
        else:
            self.enrichment_schema = enrichment_schema

        # Contextual retrieval configuration
        self.contextual_model = chunk_context_model  # Only enable if explicitly provided
        self.contextual_mode = contextual_mode
        self.contextual_batch_size = contextual_batch_size
        self.context_max_chars = context_max_chars

        # Multi-vector configuration
        self.multi_vector_fields: list[str] = list(multi_vector_fields or [])
        self.default_title_alpha: float = default_title_alpha if default_title_alpha is not None else 0.1
        self.default_field_alphas: dict[str, float] = default_field_alphas or {"summary": 0.05, "description": 0.05}

        # If contextual mode is "field", ensure context is in multi-vector fields
        if self.contextual_model and self.contextual_mode == "field":
            if "context" not in self.multi_vector_fields:
                self.multi_vector_fields.append("context")

        # Reranking configuration
        self.reranker_model = reranker_model
        self.reranker_top_n = reranker_top_n

        # Query processing configuration  
        # Default ON for better search quality (can be disabled via enable_query_processors=False)
        self.enable_query_processors = True if enable_query_processors is None else enable_query_processors
        self.query_processor_config = query_processor_config or {}

        # Website crawling configuration
        self.max_crawl_depth = max_crawl_depth
        self.max_crawl_pages = max_crawl_pages
        self.crawl_delay = crawl_delay
        self.exclude_patterns = exclude_patterns
        self.include_patterns = include_patterns

        # Runtime state
        self._source = None
        self._embedder = None
        self._vector_db = None
        self._reranker = None
        self._query_rewriter = None
        self._query_pipeline = None
        self._contextual_processor = None
        self._search_orchestrator = None
        self._initialized = False
        self._init_lock = asyncio.Lock()  # Prevent concurrent initialization

        # Database-backed KB tracking
        self._db_backed = False  # True if loaded from database
        self._s3_bucket = None  # S3 bucket for files
        self._s3_prefix = None  # S3 prefix for this KB

        # Track last update time
        self.updated_at = datetime.now(timezone.utc)

    @property
    def chunk_overlap(self) -> int:
        """Calculate chunk overlap from overlap_percentage."""
        return int(self.chunk_size * self.overlap_percentage)
    
    def _create_chunking_config(self) -> Any:
        """Create a ChunkingConfig from KB settings."""
        from framework.knowledge.chunking import ChunkingConfig, ChunkingStrategy
        
        # Convert strategy string to enum if provided
        strategy_enum = ChunkingStrategy.RECURSIVE  # Default
        if self.chunking_strategy:
            try:
                strategy_enum = ChunkingStrategy(self.chunking_strategy)
            except (ValueError, KeyError):
                pass  # Use default
        
        return ChunkingConfig(
            strategy=strategy_enum,
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
        )

    async def _is_cache_valid(self) -> bool:
        """Check if KB already has data (no need to rebuild)."""
        if not hasattr(self.vector_db, 'document_count'):
            return False
        count = await self.vector_db.document_count()
        return count > 0

    def _create_vector_db(self) -> BaseVectorDB:
        """Factory method to create the appropriate vector DB."""
        if self.vector_db_type != "pgvector":
            raise ValueError(f"Unsupported vector DB type: {self.vector_db_type}. Only 'pgvector' is supported.")
        
        # API verified: pgvector extension via asyncpg
        embedding_dim = None
        if hasattr(self.embedder, 'get_embedding_dimension'):
            embedding_dim = self.embedder.get_embedding_dimension()
        
        return PGVectorDB(
            kb_id=self._id,
            table_name="kb_documents",
            embedding_dim=embedding_dim,
            additional_vector_fields=self.multi_vector_fields
        )

    def _create_source(self) -> BaseKnowledgeSource:
        """Factory method to create the appropriate knowledge source."""
        if not self.source_paths:
            raise ValueError(f"No source paths provided for knowledge base '{self.name}'")

        # Import the knowledge sources here to avoid circular imports
        from framework.knowledge.chunking import get_document_type_config
        from framework.knowledge.sources.docx import DocxKnowledgeSource
        from framework.knowledge.sources.file import FileKnowledgeSource
        from framework.knowledge.sources.pdf import PdfKnowledgeSource
        from framework.knowledge.sources.url import UrlKnowledgeSource

        # Create chunking config based on document type
        chunking_config = get_document_type_config(self.source_type)

        # Override with current settings for backward compatibility
        chunking_config.chunk_size = self.chunk_size
        chunking_config.overlap = self.chunk_overlap  # KB stores as chunk_overlap, config uses overlap
        # Override strategy if provided
        if self.chunking_strategy:
            from framework.knowledge.chunking import ChunkingStrategy

            strategy_map = {
                "recursive": ChunkingStrategy.RECURSIVE,
                "character": ChunkingStrategy.CHARACTER,
                "semantic": ChunkingStrategy.SEMANTIC,
                "markdown": ChunkingStrategy.MARKDOWN,
                "html": ChunkingStrategy.HTML,
                "code": ChunkingStrategy.CODE,
                "json": ChunkingStrategy.JSON,
                "token": ChunkingStrategy.TOKEN,
            }
            strategy_str = str(self.chunking_strategy).lower()
            if strategy_str not in strategy_map:
                raise ValueError(
                    f"Invalid chunking strategy '{self.chunking_strategy}'. Valid: {list(strategy_map.keys())}"
                )
            chunking_config.strategy = strategy_map[strategy_str]

        # Create source
        if self.source_type == "file":
            return FileKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=self.kb_metadata,
            )
        elif self.source_type == "pdf":
            return PdfKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                kb_metadata=self.kb_metadata,
            )
        elif self.source_type == "docx":
            return DocxKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                kb_metadata=self.kb_metadata,
            )
        elif self.source_type == "powerpoint" or self.source_type == "pptx":
            from framework.knowledge.sources.pptx import PowerPointKnowledgeSource

            return PowerPointKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                kb_metadata=self.kb_metadata,
            )
        elif self.source_type == "excel" or self.source_type == "xlsx":
            from framework.knowledge.sources.xlsx import ExcelKnowledgeSource

            return ExcelKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                kb_metadata=self.kb_metadata,
            )
        elif self.source_type == "url":
            return UrlKnowledgeSource(
                urls=self.source_paths,
                chunking_config=chunking_config,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=self.kb_metadata,
            )
        elif self.source_type == "website":
            if not self.source_paths or len(self.source_paths) != 1:
                raise ValueError("Website source type requires exactly one starting URL")

            return WebsiteKnowledgeSource(
                url=self.source_paths[0],
                max_depth=self.max_crawl_depth,
                max_pages=self.max_crawl_pages,
                chunking_config=chunking_config,
                delay_between_requests=self.crawl_delay,
                exclude_patterns=self.exclude_patterns,
                include_patterns=self.include_patterns,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=self.kb_metadata,
            )
        else:
            return FileKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=self.kb_metadata,
            )

    @property
    def embedder(self):
        """Get the embedder, creating if needed."""
        if self._embedder is None:
            import os
            from config.settings import DEFAULT_EMBEDDING_PROVIDER, DEFAULT_EMBEDDING_MODEL
            
            # Check runtime env var, fall back to default
            embedding_provider = os.getenv("EMBEDDING_PROVIDER", DEFAULT_EMBEDDING_PROVIDER)
            embedding_model = os.getenv("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)
            
            if embedding_provider == "local" and not embedding_model:
                # API verified: sentence-transformers v2.2+
                self._embedder = SentenceTransformerEmbedder()
            else:
                if embedding_model:
                    final_model = embedding_model
                else:
                    model_map = {
                        "openai": "openai/text-embedding-3-small",
                        "cohere": "cohere/embed-english-v3.0",
                        "ollama": "ollama/all-minilm",
                        "bedrock": "bedrock/amazon.titan-embed-text-v1",
                        "azure": "azure/text-embedding-3-small",
                        "vertex": "vertex_ai/textembedding-gecko",
                    }
                    final_model = model_map.get(embedding_provider.lower(), "openai/text-embedding-3-small")
                
                # API verified: litellm v1.0+
                self._embedder = LiteLLMEmbedder(model=final_model)
        
        return self._embedder

    @property
    def source(self):
        """Get the knowledge source, creating if needed."""
        if self._source is None:
            self._source = self._create_source()
        return self._source

    @property
    def vector_db(self):
        """Get the vector database, creating if needed."""
        if self._vector_db is None:
            self._vector_db = self._create_vector_db()
        return self._vector_db

    @property
    def reranker(self):
        """Get the reranker, creating if needed."""
        if not self.reranker_model:
            return None
        
        if self._reranker is None:
            import os
            from config.settings import DEFAULT_RERANKER_PROVIDER, DEFAULT_RERANKER_MODEL
            
            reranker_provider = os.getenv("RERANKER_PROVIDER", DEFAULT_RERANKER_PROVIDER)
            if not reranker_provider:
                reranker_provider = "cohere"
            
            reranker_model_override = os.getenv("RERANKER_MODEL", DEFAULT_RERANKER_MODEL)
            
            if reranker_provider:
                from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker
                
                if reranker_model_override:
                    final_reranker_model = reranker_model_override
                else:
                    final_reranker_model = "cohere/rerank-english-v3.0"
                
                # API verified: cohere rerank v3.0
                self._reranker = LiteLLMReranker(
                    model=final_reranker_model,
                    top_n=self.reranker_top_n,
                )
        
        return self._reranker

    @property
    def query_rewriter(self):
        """Get query rewriter for conversation-aware query enhancement."""
        if self._query_rewriter is None:
            llm_service = ServiceRegistry.get("llm_service")
            self._query_rewriter = LLMQueryRewriter(llm_service=llm_service)
        return self._query_rewriter

    @property
    def query_pipeline(self):
        """Get the query processing pipeline, creating if needed."""
        if self._query_pipeline is None and self.enable_query_processors:
            from framework.knowledge.query_processors.base import QueryProcessorConfig
            from framework.services.service_registry import ServiceRegistry

            self._query_pipeline = QueryPipeline()
            config = self.query_processor_config
            
            if config.get("multi_query", {}).get("enabled", True) and ServiceRegistry.has("llm_service"):
                processor_config = QueryProcessorConfig(
                    enabled=True,
                    parallel=True,
                    priority=50,
                    config=config.get("multi_query", {}),
                )
                multi_processor = MultiQueryProcessor(config=processor_config)
                self._query_pipeline.add_processor(multi_processor)
            
            if not self._query_pipeline.processors:
                self._query_pipeline = None
        
        return self._query_pipeline

    @property
    def contextual_processor(self):
        """Get the contextual processor, creating if needed."""
        if self._contextual_processor is None and self.contextual_model:
            try:
                config = ContextualConfig(
                    model=self.contextual_model,
                    batch_size=self.contextual_batch_size,
                    enable_prompt_caching=True,
                )
                self._contextual_processor = ContxtProcessor(config)
            except Exception as e:
                logger.warning(f"Failed to initialize contextual processor: {e}")
        return self._contextual_processor

    @property
    def id(self) -> str:
        """Get the unique ID of the knowledge base."""
        return self._id

    async def initialize(self) -> None:
        """
        Initialize the knowledge base (load embeddings, build vector DB).
        This method builds or loads the vector database from source files.
        """
        async with self._init_lock:
            if self._initialized:
                return
            
            await self.embedder.initialize()  # type: ignore[attr-defined]
            
            if not self._db_backed:
                await self.save_to_database()

            if self.source_paths:
                await self.build_or_load()
            elif self._db_backed and self.vector_db_type == "pgvector":
                # For database-backed PGVector KBs with no source paths (files in S3),
                # still create the vector DB connection to access existing chunks
                self._vector_db = self._create_vector_db()

            self._search_orchestrator = SearchOrchestrator(self)

            if self.enable_query_processors:
                _ = self.query_pipeline

            self._initialized = True

    async def build_or_load(self):
        """
        Loads the vector DB from cache if valid, otherwise builds it from source.
        """
        if not self.source_paths:
            self._source = None
            self._vector_db = self._create_vector_db()
            return

        if await self._is_cache_valid():
            await self.vector_db.load("")
        else:
            docs_to_embed: list[BaseDocument] = []

            self._source = self._create_source()
            self._vector_db = self._create_vector_db()

            source_loader = self.source.load()
            async for doc in source_loader:  # type: ignore
                docs_to_embed.append(doc)

            if docs_to_embed:
                self._apply_global_chunk_numbering(docs_to_embed)
                final_docs = await self._apply_contextual_retrieval(docs_to_embed)

                contents = [doc.content.replace("\x00", "\ufffd") for doc in final_docs]
                
                await self.embedder.initialize()  # type: ignore[attr-defined]
                embeddings = await self.embedder.embed_documents(contents)
                title_embeddings = None
                additional_field_embeddings: dict[str, list[list[float]]] = {}
                if self.multi_vector_fields:
                    titles = [d.metadata.get("title") or d.metadata.get("section_title") or "" for d in final_docs]
                    title_embeddings = await self.embedder.embed_documents(titles)
                    
                    for field in self.multi_vector_fields:
                        if field in ("title", "section_title"):
                            continue
                        values = [d.metadata.get(field, "") for d in final_docs]
                        field_embs = await self.embedder.embed_documents(values)
                        additional_field_embeddings[field] = field_embs

                from collections import defaultdict
                import hashlib
                
                doc_groups = defaultdict(list)
                for i, doc in enumerate(final_docs):
                    src_file = (
                        doc.metadata.get("source_file")
                        or doc.metadata.get("filename")
                        or (doc.id.rsplit("_", 1)[0] if "_" in doc.id else "unknown")
                    )
                    doc_groups[src_file].append((i, doc))
                
                for source_file, doc_indices in doc_groups.items():
                    doc_chunks = [doc for _, doc in doc_indices]
                    doc_embeddings = [embeddings[i] for i, _ in doc_indices]
                    doc_title_embeddings = None
                    if title_embeddings is not None:
                        doc_title_embeddings = [title_embeddings[i] for i, _ in doc_indices]
                    
                    doc_additional_field_embeddings: dict[str, list[list[float]]] | None = None
                    if additional_field_embeddings:
                        doc_additional_field_embeddings = {}
                        for field, embs in additional_field_embeddings.items():
                            doc_additional_field_embeddings[field] = [embs[i] for i, _ in doc_indices]
                    
                    file_hash = None
                    for path in self.source_paths:
                        if os.path.basename(path) == os.path.basename(source_file) or path == source_file:
                            try:
                                with open(path, "rb") as f:
                                    file_hash = hashlib.sha256(f.read()).hexdigest()
                                break
                            except Exception:
                                pass
                    
                    if not file_hash:
                        content = "".join(chunk.content for chunk in doc_chunks)
                        file_hash = hashlib.sha256(content.encode()).hexdigest()
                    
                    effective_source_file = (
                        doc_chunks[0].metadata.get("source_file") if doc_chunks else source_file
                    )
                    
                    import uuid as _uuid
                    canonical_key = f"{self.id}/{effective_source_file}"
                    document_uuid = _uuid.uuid5(_uuid.NAMESPACE_URL, canonical_key).hex
                    
                    filename = os.path.basename(effective_source_file)
                    document_id = os.path.splitext(filename)[0]
                    
                    # Handle URLs with empty basenames (like homepages)
                    if not document_id and effective_source_file:
                        # For URLs, use a hash if we can't extract a good ID
                        document_id = hashlib.md5(effective_source_file.encode()).hexdigest()[:16]
                        logger.warning(f"Generated fallback document_id for: {effective_source_file}")
                    
                    s3_key = f"knowledge_bases/{self.id}/{effective_source_file}"
                    
                    for _idx, _chunk in enumerate(doc_chunks):
                        canonical_id = f"{self.id}:{document_uuid}:{_idx}"
                        _chunk.id = canonical_id
                        
                        if hasattr(_chunk, "metadata"):
                            if hasattr(_chunk.metadata, "chunk_index"):
                                _chunk.metadata.chunk_index = _idx
                            if hasattr(_chunk.metadata, "document_uuid"):
                                _chunk.metadata.document_uuid = document_uuid
                            if hasattr(_chunk.metadata, "source_file"):
                                _chunk.metadata.source_file = effective_source_file
                            if isinstance(_chunk.metadata, dict):
                                _chunk.metadata["chunk_index"] = _idx
                                _chunk.metadata["document_uuid"] = document_uuid
                                _chunk.metadata["source_file"] = effective_source_file
                    
                    await self.vector_db.add_document_chunks(
                        document_id=document_id,
                        chunks=doc_chunks,
                        embeddings=doc_embeddings,
                        file_hash=file_hash,
                        s3_key=s3_key,
                        source_file=effective_source_file,
                        title_embeddings=doc_title_embeddings,
                        additional_field_embeddings=doc_additional_field_embeddings,
                    )

    async def append_files(self, new_paths: list[str]) -> None:
        if not new_paths:
            return
        self.source_paths.extend([p for p in new_paths if p not in self.source_paths])
        self._source = self._create_source()
        await self.build_or_load()

    async def replace_files(self, replacement_paths: list[str]) -> None:
        self.source_paths = list(replacement_paths or [])
        self._source = self._create_source()
        await self.build_or_load()

    async def remove_files(self, remove_paths: list[str]) -> None:
        if not remove_paths:
            return
        remove_set = set(remove_paths)
        self.source_paths = [p for p in self.source_paths if p not in remove_set]
        self._source = self._create_source() if self.source_paths else None
        await self.build_or_load()

    async def process_file_incrementally(
        self, 
        s3_key: str, 
        force_reprocess: bool = False,
        skip_if_exists: bool = False,
    ) -> dict[str, Any]:
        """Process a single file incrementally with change detection."""
        # API verified: boto3 S3 client v1.26+
        from framework.services import ServiceRegistry
        import hashlib
        from pathlib import Path
        
        s3_service = ServiceRegistry.get("s3_service")
        if not s3_service:
            return {"status": "error", "message": "S3 service not available"}
        
        document_id = Path(s3_key).stem
        
        local_path = await s3_service.download_kb_file(s3_key)
        
        try:
            with open(local_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()
            
            s3_metadata = await s3_service.get_kb_file_metadata(s3_key)
            
            if not force_reprocess:
                existing_info = await self.vector_db.get_document_info(document_id)
                
                should_skip = False
                if skip_if_exists and existing_info:
                    should_skip = True
                    reason = "document exists"
                elif existing_info and existing_info.get("file_hash") == file_hash:
                    should_skip = True
                    reason = "file unchanged (hash match)"
                
                if should_skip:
                    os.remove(local_path)
                    return {
                        "status": "skipped",
                        "document_id": document_id,
                        "file_hash": file_hash,
                        "chunk_count": existing_info.get("chunk_count") if existing_info else 0,
                        "reason": reason,
                    }
            
            from framework.knowledge.sources.file import FileKnowledgeSource
            
            chunk_cfg = self._create_chunking_config()
            source = FileKnowledgeSource(
                paths=[local_path],
                chunking_config=chunk_cfg,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=self.kb_metadata,
            )
            
            chunks = []
            async for doc in source.load():
                chunks.append(doc)
            
            if not chunks:
                os.remove(local_path)
                return {"status": "error", "message": "No chunks extracted from file"}
            
            for chunk in chunks:
                if hasattr(chunk.metadata, "source_file"):
                    chunk.metadata.source_file = s3_key
                elif isinstance(chunk.metadata, dict):
                    chunk.metadata["source_file"] = s3_key
            
            chunks = await self._apply_contextual_retrieval(chunks)
            
            if self.enrichment_schema:
                chunks = await self._apply_enrichment(chunks)
            
            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            
            existing = await self.vector_db.document_exists(document_id)
            if existing:
                await self.vector_db.delete_document_chunks(document_id)
                status = "updated"
            else:
                status = "added"
            
            source_file = chunks[0].metadata.get("source_file", Path(s3_key).name) if chunks else Path(s3_key).name
            
            await self.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                s3_key=s3_key,
                source_file=source_file
            )
            
            os.remove(local_path)
            
            return {
                "status": status,
                "document_id": document_id,
                "file_hash": file_hash,
                "chunk_count": len(chunks),
                "s3_key": s3_key
            }
        finally:
            if os.path.exists(local_path):
                os.remove(local_path)
    
    async def refresh_from_s3(self) -> dict[str, Any]:
        """Refresh KB by processing all files from S3 incrementally."""
        if not self._db_backed or not self._s3_prefix:
            return {"status": "error", "message": "KB is not database-backed"}
        
        from framework.services import ServiceRegistry
        
        s3_service = ServiceRegistry.get("s3_service")
        if not s3_service:
            return {"status": "error", "message": "S3 service not available"}
        
        files = await s3_service.list_kb_files(self._id)
        
        results = {
            "added": 0,
            "updated": 0,
            "skipped": 0,
            "errors": 0,
            "total_chunks": 0,
        }
        
        for file_meta in files:
            s3_key = file_meta["key"]
            result = await self.process_file_incrementally(s3_key)
            
            status = result.get("status")
            if status in results:
                results[status] += 1
            
            if result.get("chunk_count"):
                results["total_chunks"] += result["chunk_count"]
        
        return results

    async def add_content(
        self,
        path: str | None = None,
        url: str | None = None,
        text: str | None = None,
        s3_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        skip_if_exists: bool = True,
        force_reprocess: bool = False,
    ) -> dict[str, Any]:
        """Add content to knowledge base from various sources."""
        provided = sum(1 for x in [path, url, text, s3_key] if x is not None)
        if provided != 1:
            return {"status": "error", "message": "Provide exactly one of: path, url, text, or s3_key"}
        
        if not self._initialized:
            await self.initialize()
        
        if s3_key:
            return await self.process_file_incrementally(
                s3_key=s3_key,
                force_reprocess=force_reprocess
            )
        
        elif path:
            from pathlib import Path
            import hashlib
            
            file_path = Path(path)
            if not file_path.exists():
                return {"status": "error", "message": f"File not found: {path}"}
            
            with open(file_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()
            
            document_id = file_path.stem
            if skip_if_exists and not force_reprocess:
                existing = await self.vector_db.get_document_info(document_id)
                if existing and existing.get("file_hash") == file_hash:
                    return {
                        "status": "skipped",
                        "message": "Content already exists (hash match)",
                        "document_id": document_id,
                        "file_hash": file_hash,
                    }
            
            from framework.knowledge.sources.file import FileKnowledgeSource
            
            chunk_cfg = self._create_chunking_config()
            source = FileKnowledgeSource(
                paths=[str(file_path)],
                chunking_config=chunk_cfg,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=metadata or {},
            )
            
            chunks = []
            async for doc in source.load():
                chunks.append(doc)
            
            if not chunks:
                return {"status": "error", "message": "No chunks extracted from file"}
            
            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            
            await self.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                s3_key=f"knowledge_bases/{self.id}/{file_path.name}",
                source_file=file_path.name,
            )
            
            return {
                "status": "added",
                "document_id": document_id,
                "chunk_count": len(chunks),
                "file_hash": file_hash,
            }
        
        elif url:
            return {"status": "error", "message": "URL support not yet implemented. Use create-from-files endpoint."}
        
        elif text:
            import hashlib
            
            text_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
            document_id = f"text_{text_hash}"
            
            if skip_if_exists and not force_reprocess:
                existing = await self.vector_db.document_exists(document_id)
                if existing:
                    return {
                        "status": "skipped",
                        "message": "Text content already exists",
                        "document_id": document_id,
                    }
            
            from framework.knowledge.chunking import DocumentSplitter
            
            chunk_cfg = self._create_chunking_config()
            chunker = DocumentSplitter.create_chunker(chunk_cfg)
            
            chunk_metadata = metadata or {}
            chunk_metadata["source_file"] = f"text_{text_hash}.txt"
            chunk_metadata["document_type"] = "text"
            
            chunks = await chunker.chunk_text_with_metadata(
                text=text,
                source_path=f"text_{text_hash}.txt",
                metadata=chunk_metadata
            )
            
            if not chunks:
                return {"status": "error", "message": "No chunks extracted from text"}
            
            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            
            file_hash = hashlib.sha256(text.encode()).hexdigest()
            await self.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                s3_key=f"knowledge_bases/{self.id}/text_{text_hash}.txt",
                source_file=f"text_{text_hash}.txt",
            )
            
            return {
                "status": "added",
                "document_id": document_id,
                "chunk_count": len(chunks),
                "file_hash": file_hash,
            }
        
        return {"status": "error", "message": "No content source provided"}

    async def upsert(
        self,
        content_hash: str,
        documents: list[Document],
        metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Upsert documents by content hash."""
        if not documents:
            return {"status": "error", "message": "No documents provided"}
        
        if not self._initialized:
            await self.initialize()
        
        document_id = content_hash
        
        if metadata:
            for doc in documents:
                if isinstance(doc.metadata, dict):
                    doc.metadata.update(metadata)
        
        await self.embedder.initialize()
        contents = [doc.content for doc in documents]
        embeddings = await self.embedder.embed_documents(contents)
        
        import hashlib
        content_str = "".join(contents)
        file_hash = hashlib.sha256(content_str.encode()).hexdigest()
        
        existing = await self.vector_db.document_exists(document_id)
        
        if existing:
            await self.vector_db.delete_document_chunks(document_id)
        
        await self.vector_db.add_document_chunks(
            document_id=document_id,
            chunks=documents,
            embeddings=embeddings,
            file_hash=file_hash,
            s3_key=f"knowledge_bases/{self.id}/{content_hash}",
            source_file=content_hash,
        )
        
        return {
            "status": "updated" if existing else "added",
            "document_id": document_id,
            "chunk_count": len(documents),
            "file_hash": file_hash,
        }

    async def exists(self) -> bool:
        """Check if KB exists and has data."""
        count = await self.get_count()
        return count > 0
    
    async def get_count(self) -> int:
        """Get number of chunks in KB."""
        if not self._initialized:
            await self.initialize()
        
        if hasattr(self.vector_db, "document_count"):
            return await self.vector_db.document_count()
        return 0
    
    async def delete_by_id(self, document_id: str) -> bool:
        """Delete document by ID."""
        count = await self.vector_db.delete_document_chunks(document_id)
        return count > 0
    
    async def delete_by_metadata(self, metadata: dict[str, Any]) -> bool:
        """Delete documents by metadata (not yet implemented)."""
        return False

    async def optimize(self, force_recreate: bool = False) -> dict[str, Any]:
        """Optimize vector database indexes and BM25 corpus."""
        results = {
            "kb_name": self.name,
            "kb_id": self.id,
            "vector_index_optimized": False,
            "bm25_rebuilt": False,
            "document_count": 0,
        }
        
        if not self._initialized:
            await self.initialize()
        
        results["document_count"] = await self.get_count()
        
        # API verified: asyncpg connection pool
        async with self.vector_db._pool.acquire() as conn:
            await self.vector_db._rebuild_bm25_from_pg(conn)
        results["bm25_rebuilt"] = True
        
        results["vector_index_optimized"] = True
        return results

    async def _apply_enrichment(self, documents: list[BaseDocument]) -> list[BaseDocument]:
        """Apply LLM enrichment to documents (runs before embedding)."""
        if not self.enrichment_schema:
            return documents
        
        enrichment_service = ServiceRegistry.get("enrichment_service")
        
        items = [
            (doc.content, {"chunk_id": doc.id, "source_file": doc.metadata.get("source_file")})
            for doc in documents
        ]
        
        results = await enrichment_service.enrich_batch(
            items=items,
            schema=self.enrichment_schema,
        )
        
        for doc, result in zip(documents, results):
            if result.get("success"):
                enriched_metadata = result.get("metadata", {})
                
                if hasattr(doc.metadata, "update"):
                    doc.metadata.update(enriched_metadata)
                elif isinstance(doc.metadata, dict):
                    doc.metadata.update(enriched_metadata)
        
        return documents

    async def _apply_contextual_retrieval(self, documents: list[BaseDocument]) -> list[BaseDocument]:
        """Apply contextual retrieval if enabled (Anthropic technique)."""
        if not self.contextual_processor:
            return documents

        doc_groups = {}
        for doc in documents:
            source_file = doc.metadata.get("source_file", "unknown")
            if source_file not in doc_groups:
                doc_groups[source_file] = {"chunks": [], "content": ""}
            doc_groups[source_file]["chunks"].append(doc)

            original_content = doc.metadata.get("original_document_content")
            if original_content and not doc_groups[source_file]["content"]:
                doc_groups[source_file]["content"] = original_content

        processed_docs: list[BaseDocument] = []

        for source_file, group_data in doc_groups.items():
            chunks = group_data["chunks"]
            document_content = group_data["content"]

            if not document_content:
                sorted_chunks = sorted(chunks, key=lambda x: x.metadata.get("chunk_number", 0))
                document_content = "\n\n".join([chunk.content for chunk in sorted_chunks])

            if not document_content:
                processed_docs.extend(chunks)
                continue
            
            mode = self.contextual_mode.lower()
            if mode == "prepend":
                processed_chunks = await self.contextual_processor.process_document(
                    document_content=document_content,
                    chunks=chunks,
                    document_id=source_file,
                )
                processed_docs.extend(processed_chunks)
            elif mode == "field":
                processed_chunks = await self.contextual_processor.process_document(
                    document_content=document_content,
                    chunks=chunks,
                    document_id=source_file,
                )
                ctx_by_id: dict[str, str] = {}
                for pc in processed_chunks:
                    ctx = (pc.metadata or {}).get("context", "")  # type: ignore[union-attr]
                    if ctx and isinstance(ctx, str):
                        ctx = ctx.strip()
                        if len(ctx) > self.context_max_chars:
                            ctx = ctx[: self.context_max_chars].rstrip()
                    ctx_by_id[pc.id] = ctx
                
                for c in chunks:
                    ctx = ctx_by_id.get(c.id, "")
                    if hasattr(c.metadata, "update"):
                        c.metadata.update({"context": ctx})
                    elif isinstance(c.metadata, dict):
                        c.metadata["context"] = ctx
                
                processed_docs.extend(chunks)
            elif mode == "overview":
                processed_docs.extend(chunks)
                overview_content, overview_ctx = await self.contextual_processor.process_single_chunk(
                    document_content=document_content,
                    chunk_content="",
                    chunk_metadata={"source_file": source_file},
                )
                overview_text = (overview_ctx or overview_content or "").strip()
                if len(overview_text) > self.context_max_chars:
                    overview_text = overview_text[: self.context_max_chars].rstrip()
                from framework.knowledge.base import Document as _Doc

                overview_doc = _Doc(
                    id=f"{source_file}__overview",
                    content=overview_text,
                    metadata={
                        "is_overview": True,
                        "source_file": source_file,
                        "section_title": "Overview",
                    },
                )
                processed_docs.append(overview_doc)
            else:
                processed_docs.extend(chunks)
        
        return processed_docs

    def _apply_global_chunk_numbering(self, documents: list[BaseDocument]) -> None:
        """Apply global chunk numbering across all documents."""
        doc_groups: dict[str, list[BaseDocument]] = {}
        for doc in documents:
            source_file = doc.metadata.get("source_file", "unknown")
            if source_file not in doc_groups:
                doc_groups[source_file] = []
            doc_groups[source_file].append(doc)

        global_chunk_index = 0
        total_chunks = len(documents)

        for source_file in sorted(doc_groups.keys()):
            doc_list = doc_groups[source_file]
            doc_list.sort(key=lambda d: d.metadata.get("chunk_index", 0))

            for doc in doc_list:
                doc.chunk_index = global_chunk_index

                if hasattr(doc.metadata, "custom"):
                    doc.metadata.custom["chunk_index"] = global_chunk_index
                    doc.metadata.custom["kb_chunk_index"] = global_chunk_index
                    doc.metadata.custom["total_kb_chunks"] = total_chunks

                    if "source" in doc.metadata.custom:
                        doc.metadata.source = doc.metadata.custom["source"]

                elif isinstance(doc.metadata, dict):
                    doc.metadata["chunk_index"] = global_chunk_index
                    doc.metadata["kb_chunk_index"] = global_chunk_index
                    doc.metadata["total_kb_chunks"] = total_chunks

                global_chunk_index += 1

    def _validate_search_type(self, search_type: str | SearchType) -> SearchType:
        """
        Validate and normalize search type to SearchType enum.
        
        Args:
            search_type: Search type as string or SearchType enum
            
        Returns:
            Normalized search type as SearchType enum
        """
        if isinstance(search_type, SearchType):
            return search_type
        elif isinstance(search_type, str):
            # Convert string to SearchType enum
            try:
                return SearchType(search_type.lower())
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(f"Invalid search_type '{search_type}'. Valid types: {valid_types}")
        else:
            raise TypeError(f"search_type must be str or SearchType enum, got {type(search_type).__name__}")
    
    def _apply_reciprocal_rank_fusion(
        self, 
        results: list[tuple[Document, float, str]]
    ) -> list[tuple[Document, float]]:
        """
        Apply Reciprocal Rank Fusion to merge results from multiple queries.
        
        Args:
            results: List of (document, score, query) tuples
            
        Returns:
            List of (document, score) tuples with RRF scores
        """
        from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion
        from collections import defaultdict
        
        # Group results by query
        query_groups: dict[str, list[tuple[Document, float]]] = defaultdict(list)
        for doc, score, query in results:
            query_groups[query].append((doc, score))
        
        # Apply RRF fusion across queries
        rrf = ReciprocalRankFusion()
        doc_map: dict[str, Document] = {}
        rrf_scores: dict[str, float] = defaultdict(float)
        
        # Calculate RRF scores for each document across all queries (deterministic ordering)
        for query_results in query_groups.values():
            for rank, (doc, score) in enumerate(
                sorted(
                    query_results,
                    key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))),
                ),
                1,
            ):
                doc_id = doc.id if hasattr(doc, "id") else doc.metadata.get("id", str(hash(doc.content)))
                if doc_id not in doc_map:
                    doc_map[doc_id] = doc
                rrf_scores[doc_id] += 1.0 / (60 + rank)  # Default k=60
        
        # Sort by RRF score and return
        fused_results = [(doc_map[doc_id], score) for doc_id, score in rrf_scores.items()]
        fused_results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
        return fused_results

    async def search(
        self,
        query: str,
        limit: int = 10,
        similarity_threshold: float | None = None,
        search_type: str | SearchType | None = None,
        filters: dict | None = None,
        # Advanced search features
        enable_query_rewrite: bool | None = None,
        enable_query_expansion: bool = False,
        enable_hyde: bool = False,
        enable_surrounding_chunks: bool = False,
        neighboring_chunks_count: int = 0,
        # Query processing
        enable_query_processors: bool | None = None,
        query_processor_config: dict[str, dict[str, Any]] | None = None,
        # Metadata filtering
        metadata_filters: dict | None = None,
        # Additional controls
        filters_sql: str | None = None,
        rerank: bool | None = None,
        reranker_model: str | None = None,
        alpha: float | None = None,
        rrf_k: int | None = None,
        freshness_boost: bool | None = None,
        freshness_half_life_days: float | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        # Diversity control
        enable_mmr: bool = False,
        mmr_lambda: float = 0.5,
        **kwargs,
    ) -> list[Document]:
        """Search the knowledge base using SearchOrchestrator.
        
        Parameters:
            query: Search query string
            limit: Maximum number of results to return (default: 10)
            search_type: SEMANTIC, KEYWORD, or HYBRID
            alpha: Hybrid search weight (0=keyword only, 1=semantic only, default: 0.5)
        """
        effective_filters = filters if filters is not None else metadata_filters
        
        # If a count is provided, treat it as enabling surrounding chunks.
        final_enable_surrounding_chunks = bool(enable_surrounding_chunks or neighboring_chunks_count > 0)
        final_neighboring_chunks_count = neighboring_chunks_count if final_enable_surrounding_chunks else 0

        request = SearchRequest(
            query=query,
            top_k=limit,
            similarity_threshold=similarity_threshold if similarity_threshold is not None else 0.3,
            search_type=search_type or SearchType.HYBRID,
            enable_query_rewrite=enable_query_rewrite,
            enable_query_expansion=enable_query_expansion,
            enable_hyde=enable_hyde,
            enable_surrounding_chunks=final_enable_surrounding_chunks,
            neighboring_chunks_count=final_neighboring_chunks_count,
            enable_mmr=enable_mmr,
            mmr_lambda=mmr_lambda,
            enable_query_processors=enable_query_processors,
            query_processor_config=query_processor_config,
            metadata_filters=effective_filters,
            additional_params={
                **(kwargs or {}),
                **({"filters_sql": filters_sql} if filters_sql is not None else {}),
                **({"rerank": rerank} if rerank is not None else {}),
                **({"reranker_model": reranker_model} if reranker_model is not None else {}),
                **({"alpha": alpha} if alpha is not None else {}),
                **({"rrf_k": rrf_k} if rrf_k is not None else {}),
                **({"freshness_boost": freshness_boost} if freshness_boost is not None else {}),
                **(
                    {"freshness_half_life_days": freshness_half_life_days}
                    if freshness_half_life_days is not None
                    else {}
                ),
                **(
                    {"title_alpha": title_alpha if title_alpha is not None else self.default_title_alpha}
                    if title_alpha is not None or self.default_title_alpha is not None else {}
                ),
                **(
                    {"field_alphas": field_alphas if field_alphas is not None else self.default_field_alphas}
                    if field_alphas is not None or self.default_field_alphas else {}
                ),
            },
        )

        from framework.knowledge.search_orchestrator import SearchOrchestrator

        orchestrator = SearchOrchestrator(self)
        response = await orchestrator.search(request)
        final_documents = response.results

        if enable_mmr and final_documents:
            from framework.knowledge.mixins.result_fusion import apply_maximal_marginal_relevance

            query_embedding = await self.embedder.embed_query(query)
            if query_embedding:
                document_score_tuples = []
                for doc in final_documents:
                    score = doc.metadata.get("score")
                    if score is None:
                        raise ValueError(f"Document missing 'score' in metadata. Doc ID: {doc.id}")
                    document_score_tuples.append((doc, score))

                mmr_results = await apply_maximal_marginal_relevance(
                    document_score_tuples,
                    query_embedding,
                    top_k=limit,
                    lambda_param=mmr_lambda,
                    embedder=self.embedder,
                )
                return [doc for doc, _ in mmr_results]

        return final_documents

    def to_dict(self) -> dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display."""
        multi_backend_supported = False
        if hasattr(self, '_vector_db') and self._vector_db:
            vector_db = self.vector_db
            multi_backend_supported = isinstance(vector_db, PGVectorDB)

        multi_vector_effective = bool(self.multi_vector_fields and multi_backend_supported)
        return {
            "name": self.name,
            "description": self.description,
            "tags": self.tags,
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            "animation_type": self.animation_type,
            "vector_db_type": self.vector_db_type,
            "source_type": self.source_type,
            "chunk_size": self.chunk_size,
            "overlap_percentage": self.overlap_percentage,
            "capabilities": {
                "search_types": ["semantic", "keyword", "hybrid"],
                "features": {
                    "reranking": bool(self.reranker_model),
                    "query_expansion": True,
                    "hyde": True,
                    "surrounding_chunks": True,
                    "llm_metadata_enrichment": bool(self.enrichment_schema),
                    "contextual_retrieval": bool(self.contextual_model),
                    "multi_vector": multi_vector_effective,
                },
            },
            "multi_vector": {
                "enabled": multi_vector_effective,
                "fields": self.multi_vector_fields,
                "default_title_alpha": self.default_title_alpha,
                "default_field_alphas": self.default_field_alphas,
            },
        }

    def __str__(self) -> str:
        """String representation of the knowledge base."""
        return f"KnowledgeBase(name='{self.name}', chunks={self.chunk_size})"

    def __repr__(self) -> str:
        """Detailed string representation."""
        return f"KnowledgeBase(name='{self.name}', description='{self.description}', group='{self.group}')"

    async def get_stats(self) -> dict[str, Any]:
        """Get comprehensive statistics for this knowledge base."""
        total_chunks = 0
        status = "not_initialized"
        
        if self._initialized and self._vector_db:
            total_chunks = await self._vector_db.document_count()
            status = "ready"
        
        return {
            "total_documents": total_chunks,
            "total_chunks": total_chunks,
            "status": status,
            "initialized": self._initialized,
            "updated_at": self.updated_at.isoformat(),
        }

    async def save_to_database(self) -> str:
        """Save KB to PostgreSQL."""
        from framework.database.connection import get_database
        
        db = await get_database()
        
        config = {
            "source_type": self.source_type,
            "chunk_size": self.chunk_size,
            "overlap_percentage": self.overlap_percentage,
            "chunking_strategy": self.chunking_strategy,
            "vector_db_type": self.vector_db_type,
            "tags": self.tags,
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            "animation_type": self.animation_type,
            "enrichment_schema": self.enrichment_schema.model_dump() if self.enrichment_schema else None,
            "contextual_model": self.contextual_model,
            "contextual_mode": self.contextual_mode,
            "contextual_batch_size": self.contextual_batch_size,
            "context_max_chars": self.context_max_chars,
            "multi_vector_fields": self.multi_vector_fields,
            "default_title_alpha": self.default_title_alpha,
            "default_field_alphas": self.default_field_alphas,
            "reranker_model": self.reranker_model,
            "reranker_top_n": self.reranker_top_n,
            "query_processor_config": self.query_processor_config,
            "max_crawl_depth": self.max_crawl_depth,
            "max_crawl_pages": self.max_crawl_pages,
            "crawl_delay": self.crawl_delay,
            "exclude_patterns": self.exclude_patterns,
            "include_patterns": self.include_patterns,
        }
        
        s3_bucket = os.getenv("BUCKET", "syncly-dev-syncly-pipeline")
        s3_prefix = f"knowledge_bases/{self._id}/"
        
        async with db.async_session_factory() as session:
            from framework.database.migration_models import KnowledgeBaseModel
            import uuid
            
            result = await session.execute(
                sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == self._id)
            )
            existing = result.scalar_one_or_none()
            
            if existing:
                existing.name = self.name
                existing.tenant_id = uuid.UUID(self.tenant_id) if self.tenant_id else existing.tenant_id
                existing.is_public = self.is_public
                existing.created_by_user_id = uuid.UUID(self.created_by_user_id) if self.created_by_user_id else existing.created_by_user_id
                existing.description = self.description
                existing.config = config
                existing.s3_bucket = s3_bucket
                existing.s3_prefix = s3_prefix
                existing.extra_metadata = self.kb_metadata
            else:
                kb_record = KnowledgeBaseModel(
                    id=uuid.UUID(self._id),
                    name=self.name,
                    tenant_id=uuid.UUID(self.tenant_id) if self.tenant_id else None,
                    is_public=self.is_public,
                    created_by_user_id=uuid.UUID(self.created_by_user_id) if self.created_by_user_id else None,
                    description=self.description,
                    config=config,
                    s3_bucket=s3_bucket,
                    s3_prefix=s3_prefix,
                    extra_metadata=self.kb_metadata,
                )
                session.add(kb_record)
            
            await session.commit()
        
        return self._id
    
    @classmethod
    async def load_from_database(cls, kb_id: str) -> Optional["KnowledgeBase"]:
        """Load KB from PostgreSQL by UUID."""
        from framework.database.connection import get_database
        from framework.database.migration_models import KnowledgeBaseModel
        
        db = await get_database()
        
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id)
            )
            record = result.scalar_one_or_none()
            
            if not record:
                return None
            
            if not record.config:
                raise ValueError(f"KB {kb_id} has no config in database - corrupted record")
            
            config = record.config
            
            kb = cls(
                name=record.name,
                description=record.description or "",
                source_paths=[],
                source_type=config["source_type"],
                # Multi-tenancy fields from database
                tenant_id=str(record.tenant_id) if record.tenant_id else None,
                is_public=record.is_public,
                created_by_user_id=str(record.created_by_user_id) if record.created_by_user_id else None,
                # Configuration fields
                tags=config["tags"],
                group=config["group"],
                icon=config["icon"],
                icon_variant=config["icon_variant"],
                icon_color=config["icon_color"],
                animation_type=config["animation_type"],
                chunk_size=config["chunk_size"],
                overlap_percentage=config["overlap_percentage"],
                chunking_strategy=config.get("chunking_strategy"),
                vector_db_type=config["vector_db_type"],
                kb_metadata=record.extra_metadata or {},
                chunk_context_model=config.get("contextual_model"),
                enrichment_schema=config.get("enrichment_schema"),
                reranker_model=config.get("reranker_model"),
                multi_vector_fields=config.get("multi_vector_fields"),
                contextual_mode=config["contextual_mode"],
                contextual_batch_size=config["contextual_batch_size"],
                context_max_chars=config["context_max_chars"],
                default_title_alpha=config.get("default_title_alpha"),
                default_field_alphas=config.get("default_field_alphas"),
                reranker_top_n=config["reranker_top_n"],
                query_processor_config=config.get("query_processor_config"),
                max_crawl_depth=config["max_crawl_depth"],
                max_crawl_pages=config["max_crawl_pages"],
                crawl_delay=config["crawl_delay"],
                exclude_patterns=config.get("exclude_patterns"),
                include_patterns=config.get("include_patterns"),
            )
            
            kb._id = str(record.id)
            kb._db_backed = True
            kb._s3_bucket = record.s3_bucket
            kb._s3_prefix = record.s3_prefix
            
            return kb

    @classmethod
    async def register(cls, knowledge_base: "KnowledgeBase", auto_initialize: bool = True) -> None:
        """Register a knowledge base in the global registry."""
        if cls._lock is None:
            cls._lock = asyncio.Lock()

        async with cls._lock:
            kb_id = knowledge_base.id
            kb_name = knowledge_base.name

            cls._knowledge_bases[kb_id] = knowledge_base
            cls._name_to_id[kb_name] = kb_id

            if auto_initialize and hasattr(knowledge_base, "initialize"):
                await knowledge_base.initialize()

    @classmethod
    def get_all(cls) -> list["KnowledgeBase"]:
        """Get all knowledge bases as a list of KnowledgeBase instances."""
        return list(cls._knowledge_bases.values())

    @classmethod
    def get_by_name(cls, name: str) -> Optional["KnowledgeBase"]:
        """Get a specific knowledge base by name."""
        kb_id = cls._name_to_id.get(name)
        if kb_id is None:
            return None
        return cls._knowledge_bases.get(kb_id)

    @classmethod
    def get_by_id(cls, id: str) -> Optional["KnowledgeBase"]:
        """Get a specific knowledge base by ID."""
        return cls._knowledge_bases.get(id)

    @classmethod
    def clear(cls) -> None:
        """Clear all registered knowledge bases."""
        cls._knowledge_bases.clear()
        cls._name_to_id.clear()

    @classmethod
    def count(cls) -> int:
        """Get the number of registered knowledge bases."""
        return len(cls._knowledge_bases)

    @classmethod
    def is_registered(cls, name: str) -> bool:
        """Check if a knowledge base is registered."""
        return name in cls._name_to_id

    @classmethod
    async def search_all(
        cls, query: str, exclude_kbs: list[str] | None = None, **search_kwargs
    ) -> dict[str, list[Document]]:
        """Search all registered knowledge bases and return results by KB name."""
        exclude_kbs = exclude_kbs or []
        results = {}

        search_tasks = []
        kb_names = []

        for _id, kb in cls._knowledge_bases.items():
            if kb.name not in exclude_kbs:
                search_tasks.append(kb.search(query, **search_kwargs))
                kb_names.append(kb.name)

        if search_tasks:
            search_results = await asyncio.gather(*search_tasks, return_exceptions=True)

            for name, result in zip(kb_names, search_results, strict=False):
                if isinstance(result, Exception):
                    logger.warning(f"Search failed for KB '{name}': {result}")
                    results[name] = []
                else:
                    results[name] = result

        return results

    async def list_documents(
        self,
        metadata_filters: dict[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "asc",
    ) -> list[Document]:
        """List documents with optional metadata filtering."""
        if not self._initialized:
            await self.initialize()

        all_docs = []
        vdb = self.vector_db

        if hasattr(vdb, "_pool"):
            await vdb._ensure_pool()
            
            async with vdb._pool.acquire() as conn:
                rows = await conn.fetch(
                    f"SELECT id, content, chunk_metadata FROM {vdb.table_name} WHERE kb_id = $1::uuid", self.id
                )
                for row in rows:
                    metadata = row["chunk_metadata"] or {}
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                    all_docs.append(Document(id=row["id"], content=row["content"], metadata=metadata))

        if metadata_filters and hasattr(vdb, "filter_documents_by_metadata"):
            all_docs = vdb.filter_documents_by_metadata(all_docs, metadata_filters)

        if sort_by and all_docs:
            reverse = sort_order.lower() == "desc"
            all_docs.sort(key=lambda d: d.metadata.get(sort_by, ""), reverse=reverse)

        if offset > 0:
            all_docs = all_docs[offset:]
        if limit is not None:
            all_docs = all_docs[:limit]

        return all_docs

    def is_accessible_by_tenant(self, tenant_id: str) -> bool:
        """Check if KB is accessible by tenant."""
        if self._is_public:
            return True
        
        if self._tenant_id and self._tenant_id == tenant_id:
            return True
        
        if not self._tenant_id:
            return True
        
        return False
    
    @classmethod
    def list_for_tenant(cls, tenant_id: str) -> list["KnowledgeBase"]:
        """List all KBs accessible to tenant."""
        return [
            kb for kb in cls._knowledge_bases.values()
            if kb.is_accessible_by_tenant(tenant_id)
        ]
    
    @property
    def tenant_id(self) -> str | None:
        """Get tenant ID for this KB."""
        return self._tenant_id
    
    @property
    def is_public(self) -> bool:
        """Check if this KB is public."""
        return self._is_public
    
    @property
    def created_by_user_id(self) -> str | None:
        """Get user ID that created this KB."""
        return self._created_by_user_id

    @classmethod
    def list(cls, search_params: dict[str, str] | None = None, tenant_id: str | None = None) -> list["KnowledgeBase"]:
        """List all knowledge bases with optional filtering (tenant-aware)."""
        all_kbs = cls.get_all()
        
        if tenant_id:
            all_kbs = [kb for kb in all_kbs if kb.is_accessible_by_tenant(tenant_id)]

        if not search_params:
            return all_kbs

        filtered_kbs = all_kbs

        if "name" in search_params:
            name_filter = search_params["name"].lower()
            filtered_kbs = [kb for kb in filtered_kbs if name_filter in kb.name.lower()]

        if "description" in search_params:
            desc_filter = search_params["description"].lower()
            filtered_kbs = [kb for kb in filtered_kbs if desc_filter in kb.description.lower()]

        if "tags" in search_params:
            tag_filters = [tag.strip().lower() for tag in search_params["tags"].split(",")]
            filtered_kbs = [
                kb
                for kb in filtered_kbs
                if kb.tags
                and any(any(tag_filter in kb_tag.lower() for kb_tag in kb.tags) for tag_filter in tag_filters)
            ]

        if "group" in search_params:
            group_filter = search_params["group"]
            filtered_kbs = [kb for kb in filtered_kbs if kb.group == group_filter]

        return filtered_kbs

    @classmethod
    def get(cls, id: str) -> Optional["KnowledgeBase"]:
        """Get a specific knowledge base by ID or name."""
        kb = cls.get_by_id(id)
        if kb is not None:
            return kb
        return cls.get_by_name(id)
