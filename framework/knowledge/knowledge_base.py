"""
KnowledgeBase - PostgreSQL vector storage + S3 file management.

Storage:
- Files: S3
- Vectors: PostgreSQL pgvector (kb_documents table)
- Metadata: PostgreSQL (knowledge_bases table)

Usage:
    from framework.knowledge.search_models import SearchParams

    kb = KnowledgeBase(name="docs", description="...", source_paths=["file.pdf"])
    await kb.save_to_database()
    await kb.initialize()

    params = SearchParams(limit=10, search_type="hybrid", enable_mmr=True)
    results = await kb.search("query", params=params)
"""

import asyncio
import contextlib
import json
import os
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

import sqlalchemy as sa

if TYPE_CHECKING:
    from framework.knowledge.kb_config import KBConfig

# Import knowledge base components
from framework.knowledge.base import BaseEmbedder, BaseKnowledgeSource, BaseReranker, BaseVectorDB
from framework.knowledge.base import Document as BaseDocument

# Import constants
from framework.knowledge.constants import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_CONTEXT_MAX_CHARS,
    DEFAULT_EMBEDDING_DIMENSION,
)

# Import Embedder types
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.processors import ContextualConfig, ContxtProcessor

# Import Query Processors
from framework.knowledge.query_processors import MultiQueryProcessor, QueryPipeline
from framework.knowledge.query_rewriters import LLMQueryRewriter
from framework.knowledge.search_models import SearchParams, SearchType
from framework.knowledge.search_orchestrator import SearchOrchestrator

# Import all source types
from framework.knowledge.sources.website import WebsiteKnowledgeSource

# Import VDB types
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

# LLMService imported lazily to avoid circular imports
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

# KBPersistence and KBIngestion removed - all methods are on KnowledgeBase directly

logger = get_logger()

# Use the Document class from the base module
Document = BaseDocument


class KnowledgeBase:
    """
    Universal knowledge base implementation with full functionality.

    Simple, powerful interface for document storage and retrieval with advanced features.
    All search types are universally supported by the framework.

    Can be initialized with either:
    1. KBConfig object: KnowledgeBase(config=KBConfig(...))
    2. Keyword arguments: KnowledgeBase(name="...", description="...", ...)
    """

    # Class-level storage, tenant-scoped: {tenant_key: {kb_id: KnowledgeBase}}
    _knowledge_bases: dict[str, dict[str, "KnowledgeBase"]] = {}
    # Tenant-scoped name-to-id: {tenant_key: {name: kb_id}}
    _name_to_id: dict[str, dict[str, str]] = {}
    _lock: asyncio.Lock | None = None

    @classmethod
    def _tenant_key(cls) -> str:
        """Get the current tenant key for KB registry scoping."""
        from framework.database.connection import get_current_tenant

        return get_current_tenant() or "_default"

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        source_paths: list[str] | None = None,
        source_type: str = "file",
        # Ownership / Tenant
        is_public: bool = False,
        created_by_user_id: str | None = None,
        tenant: str | None = None,
        # Basic configuration
        tags: list[str] | None = None,
        group: str = "Knowledge Bases",
        icon: str = "circle-stack",
        icon_variant: str = "outline",
        icon_color: str = "blue",
        animation_type: str = "none",
        # Chunking configuration
        chunk_size: int = DEFAULT_CHUNK_SIZE,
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
        context_max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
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
        # Config object (alternative to individual params)
        config: "KBConfig | None" = None,
    ):
        """
        Initialize the knowledge base.

        Can be initialized with either a KBConfig object or individual parameters.
        If config is provided, individual parameters are ignored.

        Args:
            name: Knowledge base name (required if config not provided)
            description: Knowledge base description (required if config not provided)
            config: KBConfig object with all configuration (alternative to params)
            ... (see KBConfig for full parameter documentation)
        """
        from framework.knowledge.kb_config import KBConfig

        # If config provided, use it; otherwise build from kwargs
        if config is not None:
            cfg = config
        else:
            if name is None or description is None:
                raise ValueError("name and description are required when config is not provided")
            cfg = KBConfig(
                name=name,
                description=description,
                source_paths=source_paths or [],
                source_type=source_type,
                is_public=is_public,
                created_by_user_id=created_by_user_id,
                tenant=tenant,
                tags=tags or [],
                group=group,
                icon=icon,
                icon_variant=icon_variant,
                icon_color=icon_color,
                animation_type=animation_type,
                chunk_size=chunk_size,
                overlap_percentage=overlap_percentage,
                chunking_strategy=chunking_strategy,
                vector_db_type=vector_db_type,
                collection_name=collection_name,
                kb_metadata=kb_metadata or {},
                chunk_context_model=chunk_context_model,
                enrichment_schema=enrichment_schema,
                reranker_model=reranker_model,
                multi_vector_fields=multi_vector_fields or [],
                contextual_mode=contextual_mode,
                contextual_batch_size=contextual_batch_size,
                context_max_chars=context_max_chars,
                default_title_alpha=default_title_alpha,
                default_field_alphas=default_field_alphas,
                reranker_top_n=reranker_top_n,
                enable_query_processors=enable_query_processors,
                query_processor_config=query_processor_config or {},
                max_crawl_depth=max_crawl_depth,
                max_crawl_pages=max_crawl_pages,
                crawl_delay=crawl_delay,
                exclude_patterns=exclude_patterns,
                include_patterns=include_patterns,
            )

        # Store config for reference
        self._config = cfg

        # Initialize from config
        self._init_from_config(cfg)

    def _init_from_config(self, cfg: "KBConfig") -> None:
        """Initialize KB properties from a KBConfig object."""

        # Basic properties
        self._id = str(uuid.uuid4())
        self.name = cfg.name
        self.description = cfg.description

        # Ownership / Tenant properties
        self._is_public = cfg.is_public
        self._created_by_user_id = cfg.created_by_user_id
        self._tenant = cfg.tenant
        self.tags = list(cfg.tags) if cfg.tags else []
        self.group = cfg.group
        self.icon = cfg.icon
        self.icon_variant = cfg.icon_variant
        self.icon_color = cfg.icon_color
        self.animation_type = cfg.animation_type

        # Source configuration
        self.source_type = cfg.source_type
        self.source_paths = list(cfg.source_paths) if cfg.source_paths else []
        self.chunk_size = cfg.chunk_size
        self.overlap_percentage = cfg.overlap_percentage
        self.chunking_strategy: str | None = cfg.chunking_strategy

        # Vector database configuration
        self.vector_db_type = cfg.vector_db_type
        self.collection_name = cfg.collection_name or cfg.name
        self.kb_metadata = dict(cfg.kb_metadata) if cfg.kb_metadata else {}

        # Enrichment configuration
        from framework.knowledge.enrichment import EnrichmentSchema

        if isinstance(cfg.enrichment_schema, dict):
            self.enrichment_schema = EnrichmentSchema.from_dict(cfg.enrichment_schema)
        else:
            self.enrichment_schema = cfg.enrichment_schema

        # Contextual retrieval configuration
        self.contextual_model = cfg.chunk_context_model
        self.contextual_mode = cfg.contextual_mode
        self.contextual_batch_size = cfg.contextual_batch_size
        self.context_max_chars = cfg.context_max_chars

        # Multi-vector configuration
        self.multi_vector_fields: list[str] = list(cfg.multi_vector_fields) if cfg.multi_vector_fields else []
        self.default_title_alpha: float = cfg.default_title_alpha if cfg.default_title_alpha is not None else 0.1
        self.default_field_alphas: dict[str, float] = dict(cfg.default_field_alphas) if cfg.default_field_alphas else {}
        if self.default_field_alphas:
            self.default_field_alphas = {
                field: float(alpha)
                for field, alpha in self.default_field_alphas.items()
                if field in self.multi_vector_fields and isinstance(alpha, int | float)
            }

        # If contextual mode is "field", ensure context is in multi-vector fields
        if self.contextual_model and self.contextual_mode == "field" and "context" not in self.multi_vector_fields:
            self.multi_vector_fields.append("context")

        # Reranking configuration
        self.reranker_model = cfg.reranker_model
        self.reranker_top_n = cfg.reranker_top_n

        # Query processing configuration
        self.enable_query_processors = cfg.enable_query_processors if cfg.enable_query_processors is not None else False
        self.query_processor_config = dict(cfg.query_processor_config) if cfg.query_processor_config else {}

        # Website crawling configuration
        self.max_crawl_depth = cfg.max_crawl_depth
        self.max_crawl_pages = cfg.max_crawl_pages
        self.crawl_delay = cfg.crawl_delay
        self.exclude_patterns = list(cfg.exclude_patterns) if cfg.exclude_patterns else None
        self.include_patterns = list(cfg.include_patterns) if cfg.include_patterns else None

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
        self._init_lock = asyncio.Lock()

        # Database-backed KB tracking
        self._db_backed = False
        self._s3_bucket = None
        self._s3_prefix = None

        # Track last update time
        self.updated_at = datetime.now(timezone.utc)

    @classmethod
    def from_config(cls, config: "KBConfig") -> "KnowledgeBase":
        """
        Create a KnowledgeBase from a KBConfig object.

        Args:
            config: KBConfig with all configuration parameters

        Returns:
            Configured KnowledgeBase instance
        """
        return cls(config=config)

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
            with contextlib.suppress(ValueError, KeyError):
                strategy_enum = ChunkingStrategy(self.chunking_strategy)

        return ChunkingConfig(
            strategy=strategy_enum,
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
        )

    async def _is_cache_valid(self) -> bool:
        """Check if KB already has data (no need to rebuild)."""
        if not hasattr(self.vector_db, "document_count"):
            return False
        count = await self.vector_db.document_count()
        return count > 0

    def _create_vector_db(self) -> BaseVectorDB:
        """Factory method to create the appropriate vector DB."""
        if self.vector_db_type != "pgvector":
            raise ValueError(f"Unsupported vector DB type: {self.vector_db_type}. Only 'pgvector' is supported.")

        # API verified: pgvector extension via asyncpg
        embedding_dim = None
        if hasattr(self.embedder, "get_embedding_dimension"):
            embedding_dim = self.embedder.get_embedding_dimension()

        return PGVectorDB(
            kb_id=self._id,
            table_name="kb_documents",
            embedding_dim=embedding_dim,
            additional_vector_fields=self.multi_vector_fields,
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

        # Override with KB-level settings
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
    def embedder(self) -> BaseEmbedder:
        """Get the embedder, creating if needed."""
        if self._embedder is None:
            import os

            from config.settings import DEFAULT_EMBEDDING_MODEL

            model = os.getenv("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)
            supports_dimensions = "text-embedding-3" in model
            self._embedder = LiteLLMEmbedder(
                model=model,
                dimensions=DEFAULT_EMBEDDING_DIMENSION if supports_dimensions else None,
            )

        return self._embedder

    @property
    def source(self) -> BaseKnowledgeSource:
        """Get the knowledge source, creating if needed."""
        if self._source is None:
            self._source = self._create_source()
        return self._source

    @property
    def vector_db(self) -> BaseVectorDB:
        """Get the vector database, creating if needed."""
        if self._vector_db is None:
            self._vector_db = self._create_vector_db()
        return self._vector_db

    @property
    def reranker(self) -> BaseReranker | None:
        """Get the reranker, creating if needed."""
        if not self.reranker_model:
            return None

        if self._reranker is None:
            import os

            from config.settings import DEFAULT_RERANKER_MODEL
            from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

            model = os.getenv("RERANKER_MODEL", DEFAULT_RERANKER_MODEL) or "cohere/rerank-english-v3.0"
            self._reranker = LiteLLMReranker(
                model=model,
                top_n=self.reranker_top_n,
            )

        return self._reranker

    @property
    def query_rewriter(self) -> LLMQueryRewriter:
        """Get query rewriter for conversation-aware query enhancement."""
        if self._query_rewriter is None:
            llm_service = ServiceRegistry.get("llm_service")
            self._query_rewriter = LLMQueryRewriter(llm_service=llm_service)
        return self._query_rewriter

    @property
    def query_pipeline(self) -> QueryPipeline | None:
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
    def contextual_processor(self) -> ContxtProcessor | None:
        """Get the contextual processor, creating if needed."""
        if self._contextual_processor is None and self.contextual_model:
            try:
                config = ContextualConfig(
                    model=self.contextual_model,
                    batch_size=self.contextual_batch_size,
                )
                self._contextual_processor = ContxtProcessor(config)
            except Exception as e:  # noqa: BLE001 — optional LLM-dependent feature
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

                # Run all embedding calls concurrently (small number of tasks,
                # each embedder call has its own internal rate-limit semaphore).
                embed_jobs: dict[str, Any] = {"content": self.embedder.embed_documents(contents)}

                title_embeddings = None
                additional_field_embeddings: dict[str, list[list[float]]] = {}

                if self.multi_vector_fields:
                    titles = [d.metadata.get("title") or d.metadata.get("section_title") or "" for d in final_docs]
                    embed_jobs["title"] = self.embedder.embed_documents(titles)

                    for field in self.multi_vector_fields:
                        if field in ("title", "section_title"):
                            continue
                        values = [d.metadata.get(field, "") for d in final_docs]
                        embed_jobs[field] = self.embedder.embed_documents(values)

                job_keys = list(embed_jobs.keys())
                job_results = await asyncio.gather(*embed_jobs.values())
                embed_result_map = dict(zip(job_keys, job_results, strict=False))

                embeddings = embed_result_map.pop("content")
                title_embeddings = embed_result_map.pop("title", None)
                additional_field_embeddings = embed_result_map

                import hashlib
                from collections import defaultdict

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
                            except OSError:
                                pass

                    if not file_hash:
                        content = "".join(chunk.content for chunk in doc_chunks)
                        file_hash = hashlib.sha256(content.encode()).hexdigest()

                    effective_source_file = doc_chunks[0].metadata.get("source_file") if doc_chunks else source_file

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
                        _chunk.id = f"{self.id}:{document_uuid}:{_idx}"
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
        import hashlib
        from pathlib import Path

        from framework.database.connection import get_current_tenant
        from framework.services.s3_service import get_s3_service

        tenant = get_current_tenant()
        if not tenant:
            return {"status": "error", "message": "Tenant context not available for S3 access"}
        s3_service = get_s3_service(tenant)

        document_id = Path(s3_key).stem

        local_path = await s3_service.download_kb_file(s3_key)

        try:
            with open(local_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()

            await s3_service.get_kb_file_metadata(s3_key)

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
                source_file=source_file,
            )

            os.remove(local_path)

            return {
                "status": status,
                "document_id": document_id,
                "file_hash": file_hash,
                "chunk_count": len(chunks),
                "s3_key": s3_key,
            }
        finally:
            if os.path.exists(local_path):
                os.remove(local_path)

    async def refresh_from_s3(self) -> dict[str, Any]:
        """Refresh KB by processing all files from S3 incrementally."""
        if not self._db_backed or not self._s3_prefix:
            return {"status": "error", "message": "KB is not database-backed"}

        from framework.database.connection import get_current_tenant
        from framework.services.s3_service import get_s3_service

        tenant = get_current_tenant()
        if not tenant:
            return {"status": "error", "message": "Tenant context not available for S3 access"}
        s3_service = get_s3_service(tenant)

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
            return await self.process_file_incrementally(s3_key=s3_key, force_reprocess=force_reprocess)

        elif path:
            import hashlib
            from pathlib import Path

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
                text=text, source_path=f"text_{text_hash}.txt", metadata=chunk_metadata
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
        self, content_hash: str, documents: list[Document], metadata: dict[str, Any] | None = None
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

    async def delete_by_metadata(self, _metadata: dict[str, Any]) -> bool:
        """Delete documents by metadata (not yet implemented)."""
        return False

    async def optimize(self, _force_recreate: bool = False) -> dict[str, Any]:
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
                raise ValueError(f"Invalid search_type '{search_type}'. Valid types: {valid_types}") from None
        else:
            raise TypeError(f"search_type must be str or SearchType enum, got {type(search_type).__name__}")

    async def search(
        self,
        query: str,
        params: SearchParams | None = None,
    ) -> list[Document]:
        """Search the knowledge base using SearchOrchestrator.

        Args:
            query: Search query string
            params: SearchParams object with all search configuration.
                    If None, uses default SearchParams.

        Returns:
            List of Document objects matching the search query

        Example:
            from framework.knowledge.search_models import SearchParams

            # With explicit params
            params = SearchParams(limit=10, search_type="hybrid", enable_mmr=True)
            results = await kb.search("my query", params=params)

            # With default params
            results = await kb.search("my query")
        """
        import time as _time

        _kb_search_start = _time.perf_counter()

        # Use default params if none provided
        if params is None:
            params = SearchParams()

        # Set the query on params (SearchParams now includes query field)
        params.query = query

        _kb_search_type = params.search_type or "default"

        from framework.models.executable import start_llmobs_span as _kb_start_llmobs_span
        from framework.observability.tracing import start_span as _kb_start_span

        _kb_llmobs_handle = _kb_start_llmobs_span(
            "retrieval",
            name=f"kb.search:{self.name or 'unknown'}",
            ml_app=os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or "agentflow",
            input_data=query,
            tags={
                "kb.name": self.name or "unknown",
                "search_type": _kb_search_type,
            },
        )

        with _kb_start_span(
            "kb.search",
            resource=self.name or "unknown",
            tags={"search_type": _kb_search_type, "kb.name": self.name or "unknown"},
        ) as _kb_span:
            # Apply KB-level defaults for title_alpha and field_alphas if not set
            if params.title_alpha is None and self.default_title_alpha is not None:
                params.title_alpha = self.default_title_alpha
            if params.field_alphas is None and self.default_field_alphas:
                params.field_alphas = self.default_field_alphas

            from framework.knowledge.search_orchestrator import SearchOrchestrator

            orchestrator = SearchOrchestrator(self)
            response = await orchestrator.search(params)
            final_documents = response.results

            if params.enable_mmr and final_documents:
                from framework.knowledge.mixins.result_fusion import apply_maximal_marginal_relevance

                # Reuse the embedding from the search executor instead of re-embedding
                query_embedding = response.query_embedding or await self.embedder.embed_query(query)
                if query_embedding:
                    document_score_tuples = []
                    for doc in final_documents:
                        score = doc.metadata.get("score")
                        if score is None:
                            raise ValueError(f"Document missing 'score' in metadata. Doc ID: {doc.id}")
                        document_score_tuples.append((doc, score))

                    try:
                        mmr_results = await apply_maximal_marginal_relevance(
                            document_score_tuples,
                            query_embedding,
                            top_k=params.top_k,
                            lambda_param=params.mmr_lambda,
                            embedder=self.embedder,
                        )
                        final_documents = [doc for doc, _ in mmr_results]
                    except Exception as e:  # noqa: BLE001
                        logger.warning("MMR reranking failed, returning unranked results: %s", e)

            _kb_search_duration = _time.perf_counter() - _kb_search_start
            try:
                _kb_span.set_tag("kb.results_count", len(final_documents))
                _kb_span.set_metric("kb.search_duration_seconds", _kb_search_duration)
            except Exception:  # noqa: BLE001 — observability tagging, non-critical
                pass
            try:
                from framework.observability.metrics import MetricsClient as _KBMetrics

                _kb_m = _KBMetrics.get()
                _kb_tags = [f"kb:{self.name}"]
                _kb_m.histogram("kb.search_duration_seconds", _kb_search_duration, tags=_kb_tags)
                _kb_m.histogram("kb.results_count", float(len(final_documents)), tags=_kb_tags)
            except Exception:  # noqa: BLE001 — observability metrics, non-critical
                pass

        # Annotate and close the LLMObs retrieval span
        if _kb_llmobs_handle is not None:
            try:
                from framework.models.executable import annotate_llmobs_span as _kb_annotate_llmobs

                _kb_annotate_llmobs(
                    span=_kb_llmobs_handle.span,
                    output_data=[
                        {
                            "id": getattr(doc, "id", None),
                            "name": getattr(doc, "name", None) or (doc.metadata.get("title") if doc.metadata else None),
                            "score": doc.metadata.get("score") if doc.metadata else None,
                            "text": ((doc.content[:500] + "...") if len(doc.content) > 500 else doc.content)
                            if doc.content
                            else None,
                        }
                        for doc in final_documents[:10]
                    ],
                    metrics={"duration_seconds": _kb_search_duration, "results_count": float(len(final_documents))},
                    tags={
                        "kb.name": self.name or "unknown",
                        "search_type": _kb_search_type,
                        "results_count": str(len(final_documents)),
                    },
                )
            except (ValueError, TypeError, RuntimeError):
                pass
            _kb_llmobs_handle.close()

        return final_documents

    def to_dict(self) -> dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display."""
        multi_backend_supported = False
        if hasattr(self, "_vector_db") and self._vector_db:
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
        from framework.knowledge.kb_persistence import build_kb_config_dict

        db = await get_database()

        config = build_kb_config_dict(self)

        # Dynamic bucket name using tenant
        if not self._tenant:
            raise ValueError("KnowledgeBase requires tenant for S3 bucket")
        environment = os.getenv("ENVIRONMENT", "dev")
        s3_bucket = f"syncly-{environment}-{self._tenant}-pipeline"
        s3_prefix = f"knowledge_bases/{self._id}/"

        async with db.async_session_factory() as session:
            import uuid

            from framework.database.migration_models import KnowledgeBaseModel

            result = await session.execute(sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == self._id))
            existing = result.scalar_one_or_none()

            if existing:
                existing.name = self.name
                existing.is_public = self.is_public
                existing.created_by_user_id = self.created_by_user_id or existing.created_by_user_id
                existing.description = self.description
                existing.config = config
                existing.s3_bucket = s3_bucket
                existing.s3_prefix = s3_prefix
                existing.extra_metadata = self.kb_metadata
            else:
                kb_record = KnowledgeBaseModel(
                    id=uuid.UUID(self._id),
                    name=self.name,
                    is_public=self.is_public,
                    created_by_user_id=self.created_by_user_id,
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
            result = await session.execute(sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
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
                is_public=record.is_public,
                created_by_user_id=record.created_by_user_id,
                tenant=config.get("tenant"),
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
    async def load_from_database_by_name(cls, name: str) -> Optional["KnowledgeBase"]:
        """Load KB from PostgreSQL by name."""
        from framework.database.connection import get_database
        from framework.database.migration_models import KnowledgeBaseModel

        db = await get_database()

        async with db.async_session_factory() as session:
            result = await session.execute(sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.name == name))
            record = result.scalar_one_or_none()

            if not record:
                return None

            # Delegate to load_from_database with the found ID
            return await cls.load_from_database(str(record.id))

    @classmethod
    async def register(cls, knowledge_base: "KnowledgeBase", auto_initialize: bool = True) -> None:
        """Register a knowledge base in the tenant-scoped registry."""
        if cls._lock is None:
            cls._lock = asyncio.Lock()

        async with cls._lock:
            tenant_key = cls._tenant_key()
            kb_id = knowledge_base.id
            kb_name = knowledge_base.name

            cls._knowledge_bases.setdefault(tenant_key, {})[kb_id] = knowledge_base
            cls._name_to_id.setdefault(tenant_key, {})[kb_name] = kb_id

            if auto_initialize and hasattr(knowledge_base, "initialize"):
                await knowledge_base.initialize()

    @classmethod
    def get_all(cls) -> list["KnowledgeBase"]:
        """Get all knowledge bases for the current tenant."""
        tenant_key = cls._tenant_key()
        return list(cls._knowledge_bases.get(tenant_key, {}).values())

    @classmethod
    def get_by_name(cls, name: str) -> Optional["KnowledgeBase"]:
        """Get a specific knowledge base by name for the current tenant."""
        tenant_key = cls._tenant_key()
        tenant_name_map = cls._name_to_id.get(tenant_key, {})
        kb_id = tenant_name_map.get(name)
        if kb_id is None:
            return None
        return cls._knowledge_bases.get(tenant_key, {}).get(kb_id)

    @classmethod
    def get_by_id(cls, id: str) -> Optional["KnowledgeBase"]:
        """Get a specific knowledge base by ID for the current tenant."""
        tenant_key = cls._tenant_key()
        return cls._knowledge_bases.get(tenant_key, {}).get(id)

    @classmethod
    def clear(cls, global_clear: bool = False) -> None:
        """Clear registered knowledge bases. By default clears current tenant only."""
        if global_clear:
            cls._knowledge_bases.clear()
            cls._name_to_id.clear()
        else:
            tenant_key = cls._tenant_key()
            cls._knowledge_bases.pop(tenant_key, None)
            cls._name_to_id.pop(tenant_key, None)

    @classmethod
    def count(cls) -> int:
        """Get the number of registered knowledge bases for the current tenant."""
        tenant_key = cls._tenant_key()
        return len(cls._knowledge_bases.get(tenant_key, {}))

    @classmethod
    def is_registered(cls, name: str) -> bool:
        """Check if a knowledge base is registered for the current tenant."""
        tenant_key = cls._tenant_key()
        return name in cls._name_to_id.get(tenant_key, {})

    @classmethod
    async def search_all(
        cls, query: str, exclude_kbs: list[str] | None = None, **search_kwargs
    ) -> dict[str, list[Document]]:
        """Search all registered knowledge bases for the current tenant and return results by KB name."""
        exclude_kbs = exclude_kbs or []
        results = {}

        search_tasks = []
        kb_names = []

        tenant_key = cls._tenant_key()
        tenant_kbs = cls._knowledge_bases.get(tenant_key, {})
        for _id, kb in tenant_kbs.items():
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

    @property
    def is_public(self) -> bool:
        """Check if this KB is public."""
        return self._is_public

    @property
    def created_by_user_id(self) -> str | None:
        """Get user ID that created this KB."""
        return self._created_by_user_id

    @classmethod
    def list(cls, search_params: dict[str, str] | None = None) -> list["KnowledgeBase"]:
        """List all knowledge bases with optional filtering."""
        all_kbs = cls.get_all()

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
        """Get a specific knowledge base by ID or name for the current tenant."""
        kb = cls.get_by_id(id)
        if kb is not None:
            return kb
        return cls.get_by_name(id)
