"""
KnowledgeBase - Universal Knowledge Base Implementation

This module provides the foundational KnowledgeBase class that provides
standardized access to any vector database implementation following the
same patterns as BaseTool and BaseAgent.

Key Features:
1. Universal Interface: Standardized search methods across all KB implementations
2. Simple Configuration: Direct kwargs instead of complex config objects
3. UI Integration: Rich metadata for frontend display and organization
4. Advanced Features: Query rewriting, reranking, multiple search types
5. Caching: Automatic caching and validation of processed documents
6. Multiple Sources: Support for files, PDFs, URLs, and more

Usage:
    # Simple usage
    kb = KnowledgeBase(
        name="my_docs",
        description="My document collection",
        source_paths=["./docs/*.pdf", "./docs/*.txt"]
    )

    # Advanced usage
    kb = KnowledgeBase(
        name="advanced_kb",
        description="Advanced knowledge base",
        source_paths=["./docs/"],
        source_type="pdf",
        vector_db_type="chroma",
        enable_reranking=True,
        enable_query_rewriting=True
    )

    # Search with options
    results = await kb.search(
        "What is machine learning?",
        search_type="hybrid",
        top_k=10,
        enable_query_expansion=True
    )
"""

import asyncio
import hashlib
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

# LLMService imported lazily to avoid circular imports
from ..logging.enhanced_logger import get_logger
from ..services import ServiceRegistry

# Import knowledge base components
from .base import BaseKnowledgeSource, BaseVectorDB
from .base import Document as BaseDocument

# Import Embedder types
from .embedders.sentence_transformer import SentenceTransformerEmbedder

# Import Query Rewriters
# from .query_rewriters.llm_rewriter import LLMQueryRewriter
# Import Contextual Processor
from .processors import ContextualConfig, ContxtProcessor

# Import Query Processors
from .query_processors import MultiQueryProcessor, QueryPipeline
from .query_rewriters.llm_rewriter import LLMQueryRewriter
from .rerankers.sentence_transformer import SentenceTransformerReranker
from .search_models import SearchRequest, SearchType
from .search_orchestrator import SearchOrchestrator

# Import all source types
from .sources.website import WebsiteKnowledgeSource
from .vectordb.chroma_db import ChromaVectorDB

# Import VDB types
from .vectordb.faiss_db import FaissVectorDB
from .vectordb.pgvector_db import PGVectorDB

logger = get_logger()

# SearchType moved to search_models.py to avoid circular imports

# Use the Document class from the base module
Document = BaseDocument


class KnowledgeBase:
    """
    Universal knowledge base implementation with full functionality.

    Simple, powerful interface for document storage and retrieval with advanced features.
    All search types are universally supported by the framework.
    """

    # Class-level storage (replaces Registry)
    _knowledge_bases: dict[str, "KnowledgeBase"] = {}  # ID -> KnowledgeBase
    _name_to_id: dict[str, str] = {}  # Name -> ID mapping
    _lock: asyncio.Lock | None = None

    def __init__(
        self,
        name: str,
        description: str,
        source_paths: list[str] | None = None,
        # Basic configuration
        tags: list[str] | None = None,
        group: str = "Knowledge Bases",
        icon: str = "circle-stack",
        # Source configuration
        source_type: str = "file",
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        chunking_strategy: str | None = None,
        # Search defaults - Updated based on RAG evaluation results (September 2025)
        search_type: str = "hybrid",  # Changed from "semantic" for better performance
        top_k: int = 10,  # Increased from 5 for better recall
        similarity_threshold: float = 0.3,  # Kept at 0.3 (matches evaluation success)
        # Vector database configuration
        vector_db_type: str = "faiss",
        collection_name: str | None = None,
        # Advanced features (initialization time)
        enable_reranking: bool = False,
        enable_query_rewriting: bool = False,
        reranker_model: str = "ms-marco-TinyBERT-L-2-v2",
        reranker_top_n: int = 10,
        # Query processing features
        enable_query_processors: bool | None = None,
        query_processor_config: dict[str, Any] | None = None,
        # Contextual retrieval features
        enable_contextual_retrieval: bool | None = None,
        contextual_model: str = "openai/gpt-5-mini",
        contextual_batch_size: int = 10,
        # Metadata and enrichment
        default_metadata: dict[str, Any] | None = None,
        per_file_metadata: dict[str, dict[str, Any]] | None = None,
        enable_llm_enrichment: bool = False,
        # UI configuration
        icon_variant: str = "outline",
        icon_color: str = "blue",
        animation_type: str = "none",
        # ML Processing configuration
        enable_ml_processing: bool = False,
        enable_layout_detection: bool = True,
        enable_table_extraction: bool = True,
        ml_confidence_threshold: float = 0.6,
        # Website crawling configuration (for source_type="website")
        max_crawl_depth: int = 3,
        max_crawl_pages: int = 20,
        crawl_delay: float = 1.0,
        exclude_patterns: list[str] | None = None,
        include_patterns: list[str] | None = None,
        **kwargs,
    ):
        """
        Initialize the knowledge base.

        Args:
            name: Knowledge base name
            description: Knowledge base description
            source_paths: Paths to source files/directories
            tags: Optional tags for categorization
            group: UI group for organization
            icon: Icon name for UI display
            source_type: Type of source ("file", "pdf", "docx", "url")
            chunk_size: Size of text chunks for processing
            chunk_overlap: Overlap between chunks
            search_type: Default search type ("semantic", "keyword", "hybrid")
            top_k: Default number of results to return
            similarity_threshold: Minimum similarity score for results
            vector_db_type: Vector database type ("faiss", "chroma")
            collection_name: Name for vector database collection
            enable_reranking: Enable result reranking
            enable_query_rewriting: Enable query rewriting with LLM
            reranker_model: Model to use for reranking
            reranker_top_n: Max results to rerank
            icon_variant: Icon style ("outline", "solid")
            icon_color: Icon color for UI
        """
        # Basic properties
        self._id = str(uuid.uuid4())  # Generate unique ID
        self.name = name
        self.description = description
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
        self.chunk_overlap = chunk_overlap
        # Optional chunking strategy override (string of ChunkingStrategy)
        self.chunking_strategy: str | None = chunking_strategy

        # Search defaults
        self.search_type = self._validate_search_type(search_type)
        self.top_k = top_k
        self.similarity_threshold = similarity_threshold

        # Vector database configuration
        self.vector_db_type = vector_db_type
        self.collection_name = collection_name or name
        # Multi-vector configuration
        self.enable_multi_vector: bool = bool(kwargs.get("enable_multi_vector", False))
        # field weights like {"title": 0.3, "section_title": 0.1, "summary": 0.2}
        self.multi_vector_weights: dict[str, float] = kwargs.get(
            "multi_vector_weights", {"title": 0.3, "body": 0.7}
        )
        # fields to embed in addition to body
        self.multi_vector_fields: list[str] = kwargs.get(
            "multi_vector_fields", ["title", "section_title", "summary", "description"]
        )  # user or LLM-generated
        # If PGVector is in use, pass fields to VDB so it can create columns
        # Retrieval presets and KB-level defaults
        self.retrieval_preset: str | None = kwargs.get("retrieval_preset")
        self.default_title_alpha: float | None = kwargs.get("default_title_alpha")
        self.default_field_alphas: dict[str, float] = kwargs.get(
            "default_field_alphas", {}
        )

        # Sensible defaults for multi-vector weighting
        try:
            mv_fields = set(self.multi_vector_fields or [])
            # Default a small title weight if title/section_title present and not explicitly provided
            if self.default_title_alpha is None and (
                "title" in mv_fields or "section_title" in mv_fields
            ):
                self.default_title_alpha = 0.1
            # Default small weights for summary/description if present and not set
            field_defaults: dict[str, float] = {}
            for candidate, w in [("summary", 0.05), ("description", 0.05)]:
                if (
                    candidate in mv_fields
                    and candidate not in self.default_field_alphas
                ):
                    field_defaults[candidate] = w
            if field_defaults:
                merged = {**field_defaults, **self.default_field_alphas}
                # Normalize cap: keep total extra weight <= 0.3 (so body keeps majority)
                total_extra = float(self.default_title_alpha or 0.0) + sum(
                    merged.values()
                )
                cap = 0.3
                if total_extra > cap and total_extra > 0:
                    scale = cap / total_extra
                    if self.default_title_alpha:
                        self.default_title_alpha = (
                            float(self.default_title_alpha) * scale
                        )
                    merged = {k: float(v) * scale for k, v in merged.items()}
                self.default_field_alphas = merged
        except Exception as e:
            # Fail-safe: leave as-is on any error but log it properly
            from framework.knowledge.internals.error_handling import (
                ErrorCategory,
                ErrorSeverity,
                log_structured_error_sync,
            )

            log_structured_error_sync(
                message=str(e),
                category=ErrorCategory.CONFIGURATION,
                severity=ErrorSeverity.LOW,
                operation="multi_vector_field_initialization",
                context={"kb_name": getattr(self, "name", "unknown")},
                original_exception=e,
            )

        # Advanced features (initialization time)
        self.enable_reranking = enable_reranking
        self.enable_query_rewriting = enable_query_rewriting
        # Normalize reranker model to known-good identifiers for FlashRank
        if isinstance(reranker_model, str) and reranker_model.startswith(
            "sentence-transformers/"
        ):
            logger.warning(
                f"Unsupported reranker model '{reranker_model}' detected; defaulting to 'ms-marco-TinyBERT-L-2-v2'"
            )
            self.reranker_model = "ms-marco-TinyBERT-L-2-v2"
        else:
            self.reranker_model = reranker_model
        self.reranker_top_n = reranker_top_n

        # Query processing features - sensible default ON
        self.enable_query_processors = (
            True if enable_query_processors is None else enable_query_processors
        )
        self.query_processor_config = query_processor_config or {}

        # Contextual retrieval features - sensible default ON
        self.enable_contextual_retrieval = (
            True if enable_contextual_retrieval is None else enable_contextual_retrieval
        )
        self.contextual_model = contextual_model
        self.contextual_batch_size = contextual_batch_size
        # Metadata and enrichment
        self.default_metadata = default_metadata or {}
        self.per_file_metadata = per_file_metadata or {}
        self.enable_llm_enrichment = enable_llm_enrichment

        # ML processing configuration - store as instance attributes
        self.enable_ml_processing = enable_ml_processing
        self.enable_layout_detection = enable_layout_detection
        self.enable_table_extraction = enable_table_extraction
        self.ml_confidence_threshold = ml_confidence_threshold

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

        # Cache configuration (path derived dynamically from current config)
        self.cache_dir = os.path.join("uploads", ".cache", "knowledge")

        # Store source info for API compatibility
        self.source_info = {
            "source_paths": self.source_paths,
            "source_type": self.source_type,
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }

    def _validate_search_type(self, search_type: str | SearchType) -> SearchType:
        """Validate and normalize the search type."""
        if isinstance(search_type, str):
            # Handle legacy bm25 mapping
            if search_type == "bm25":
                search_type = "keyword"
            try:
                return SearchType(search_type)
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(
                    f"Invalid search type '{search_type}'. Valid types: {valid_types}"
                )
        elif isinstance(search_type, SearchType):
            return search_type
        else:
            raise ValueError(
                f"Search type must be string or SearchType enum, got {type(search_type)}"
            )

    def _get_config_hash(self) -> str:
        """Creates a hash of the config to use as a cache key.

        Use only stable inputs so caches persist across process restarts and instances.
        """
        source_paths = sorted(self.source_paths or [])
        collection_key = self.collection_name or self.name
        # Bump this version whenever indexing/embedding/scoring logic changes to invalidate caches
        INDEX_VERSION = "2"
        hash_content = (
            f"{self.name}:{collection_key}:{self.source_type}:{','.join(source_paths)}:"
            f"{self.chunk_size}:{self.chunk_overlap}:{self.vector_db_type}"
        )
        # Include index version so caches rebuild after core logic changes
        hash_content += f":v{INDEX_VERSION}"
        if self.enable_reranking:
            hash_content += f":rerank_{self.reranker_model}_{self.reranker_top_n}"
        if self.enable_query_rewriting:
            hash_content += ":rewrite_enabled"
        return hashlib.md5(hash_content.encode()).hexdigest()

    def _get_cache_path(self) -> str:
        """Return the cache path for the current configuration."""
        return os.path.join(self.cache_dir, self._get_config_hash())

    def _is_cache_valid(self) -> bool:
        """Checks if the cached index is up-to-date in a backend-agnostic way.

        Delegates existence checks to the vector DB and, if desired, backends can
        implement stronger staleness detection. For file-backed sources, we do a
        lightweight presence check only.
        """
        try:
            cache_path = self._get_cache_path()
            return bool(self.vector_db.index_exists(cache_path))
        except Exception:
            return False

    def _create_vector_db(self) -> BaseVectorDB:
        """Factory method to create the appropriate vector DB, namespaced by embedder signature.

        Namespacing the collection by embedder ensures index/query embedding model consistency.
        """
        # Derive embedder signature
        embedder_model = None
        try:
            embedder_model = getattr(self.embedder, "model_name", None) or getattr(
                self.embedder, "model", None
            )
            if hasattr(embedder_model, "model_name"):
                embedder_model = getattr(embedder_model, "model_name", None)
        except Exception:
            embedder_model = None
        embedder_tag = str(embedder_model) if embedder_model else "unknown-embedder"
        collection_name = f"{self.collection_name}__{embedder_tag}"

        if self.vector_db_type == "faiss":
            return FaissVectorDB()
        elif self.vector_db_type == "chroma":
            # Store Chroma data alongside other KB caches under uploads
            path = os.path.join("uploads", ".cache", "knowledge", "chroma", self.name)
            return ChromaVectorDB(
                path=path, collection_name=collection_name, embedder=self.embedder
            )
        elif self.vector_db_type == "pgvector":
            # Provide kb_id namespaced by collection name and embedder signature for stable reuse across runs
            kb_partition = f"{self.collection_name}__{embedder_tag}"
            return PGVectorDB(
                kb_id=kb_partition, additional_vector_fields=self.multi_vector_fields
            )
        else:
            raise ValueError(f"Unsupported vector DB type: {self.vector_db_type}")

    def _create_source(self) -> BaseKnowledgeSource:
        """Factory method to create the appropriate knowledge source."""
        if not self.source_paths:
            raise ValueError(
                f"No source paths provided for knowledge base '{self.name}'"
            )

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
        chunking_config.chunk_overlap = self.chunk_overlap
        # Optional: override strategy if provided
        try:
            if getattr(self, "chunking_strategy", None):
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
                cs = strategy_map.get(str(self.chunking_strategy).lower())
                if cs:
                    chunking_config.strategy = cs
        except Exception:
            pass

        # Get ML processing parameters (with fallbacks for backward compatibility)
        enable_ml_processing = getattr(self, "enable_ml_processing", False)
        enable_layout_detection = getattr(self, "enable_layout_detection", True)
        enable_table_extraction = getattr(self, "enable_table_extraction", True)
        ml_confidence_threshold = getattr(self, "ml_confidence_threshold", 0.6)

        # Create source with enhanced chunking and ML processing
        if self.source_type == "file":
            return FileKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        elif self.source_type == "pdf":
            return PdfKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        elif self.source_type == "docx":
            return DocxKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        elif self.source_type == "powerpoint" or self.source_type == "pptx":
            # NEW: PowerPoint support
            from framework.knowledge.sources.pptx import PowerPointKnowledgeSource

            return PowerPointKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        elif self.source_type == "excel" or self.source_type == "xlsx":
            # NEW: Excel support
            from framework.knowledge.sources.xlsx import ExcelKnowledgeSource

            return ExcelKnowledgeSource(
                paths=self.source_paths,
                chunking_config=chunking_config,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        elif self.source_type == "url":
            return UrlKnowledgeSource(
                urls=self.source_paths,
                chunking_config=chunking_config,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        elif self.source_type == "website":
            # Website crawling support - expect single URL in source_paths
            if not self.source_paths or len(self.source_paths) != 1:
                raise ValueError(
                    "Website source type requires exactly one starting URL"
                )

            # Get website-specific parameters from the KnowledgeBase instance
            max_depth = getattr(self, "max_crawl_depth", 3)
            max_pages = getattr(self, "max_crawl_pages", 20)
            crawl_delay = getattr(self, "crawl_delay", 1.0)
            exclude_patterns = getattr(self, "exclude_patterns", None)
            include_patterns = getattr(self, "include_patterns", None)

            return WebsiteKnowledgeSource(
                url=self.source_paths[0],
                max_depth=max_depth,
                max_pages=max_pages,
                chunking_config=chunking_config,
                delay_between_requests=crawl_delay,
                exclude_patterns=exclude_patterns,
                include_patterns=include_patterns,
                enable_llm_enrichment=self.enable_llm_enrichment,
                extra_metadata=self.default_metadata,
                per_file_metadata=self.per_file_metadata,
                # ML processing parameters
                enable_ml_processing=enable_ml_processing,
                enable_layout_detection=enable_layout_detection,
                enable_table_extraction=enable_table_extraction,
                ml_confidence_threshold=ml_confidence_threshold,
            )
        else:
            # Fallback to file source with legacy parameters for backward compatibility
            return FileKnowledgeSource(
                paths=self.source_paths,
                chunk_size=self.chunk_size,
                chunk_overlap=self.chunk_overlap,
            )

    @property
    def embedder(self):
        """Get the embedder, creating if needed."""
        if self._embedder is None:
            self._embedder = SentenceTransformerEmbedder()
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
        if self._reranker is None and self.enable_reranking:
            self._reranker = SentenceTransformerReranker(model_name=self.reranker_model)
        return self._reranker

    @property
    def query_rewriter(self):
        """Get the query rewriter, creating if needed."""
        if self._query_rewriter is None and self.enable_query_rewriting:
            try:
                from ..llm.llm_service import LLMService  # Lazy import to avoid circular dependency
                llm_service = ServiceRegistry.get("llm_service", LLMService)
                self._query_rewriter = LLMQueryRewriter(llm_service=llm_service)
            except ValueError:
                logger.warning("LLM service not available for query rewriting")
        return self._query_rewriter

    @property
    def query_pipeline(self):
        """Get the query processing pipeline, creating if needed."""
        if self._query_pipeline is None and self.enable_query_processors:
            try:
                # Create the query pipeline
                self._query_pipeline = QueryPipeline()

                # Add default processors based on configuration
                config = self.query_processor_config

                # Add Multi-Query processor if enabled (default)
                if config.get("multi_query", {}).get("enabled", True):
                    multi_config = config.get("multi_query", {})
                    # Only add MultiQueryProcessor if LLM service is available
                    from framework.services.service_registry import ServiceRegistry

                    from .query_processors.base import QueryProcessorConfig

                    if not ServiceRegistry.has("llm_service"):
                        logger.info(
                            "LLM service not available; skipping MultiQueryProcessor"
                        )
                    else:
                        processor_config = QueryProcessorConfig(
                            enabled=True,
                            parallel=True,
                            priority=50,
                            config=multi_config,
                        )
                        multi_processor = MultiQueryProcessor(config=processor_config)
                        self._query_pipeline.add_processor(multi_processor)
                        logger.info("Added MultiQueryProcessor to pipeline")

                # Future: Add other processors here (decomposition, step-back, etc.)

                if not self._query_pipeline.processors:
                    # If no processors were added, avoid returning a pipeline to prevent warnings downstream
                    logger.info(
                        "Query pipeline has no processors; disabling query processors for this KB instance"
                    )
                    self._query_pipeline = None
                else:
                    logger.info(
                        f"Initialized query pipeline with {len(self._query_pipeline.processors)} processors"
                    )

            except Exception as e:
                logger.warning(f"Failed to initialize query pipeline: {e}")
        return self._query_pipeline

    @property
    def contextual_processor(self):
        """Get the contextual processor, creating if needed."""
        if self._contextual_processor is None and self.enable_contextual_retrieval:
            try:
                config = ContextualConfig(
                    model=self.contextual_model,
                    batch_size=self.contextual_batch_size,
                    enable_prompt_caching=True,
                )
                self._contextual_processor = ContxtProcessor(config)
                logger.info(
                    f"Initialized contextual retrieval with model: {self.contextual_model}"
                )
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

            try:
                # Ensure embedder is initialized before any search/build
                try:
                    await self.embedder.initialize()  # type: ignore[attr-defined]
                except Exception as e:
                    logger.error(
                        f"Failed to initialize embedder for KB '{self.name}': {e}",
                        exc_info=True,
                    )
                    raise RuntimeError(
                        f"Embedder initialization failed for KB '{self.name}': {e}"
                    ) from e
                # If no sources are provided, skip build/load but still initialize orchestrator
                if self.source_paths:
                    await self.build_or_load()

                # Initialize search orchestrator regardless of build status
                self._search_orchestrator = SearchOrchestrator(self)

                # Initialize query pipeline during startup (not lazily during first search)
                if self.enable_query_processors:
                    try:
                        _ = (
                            self.query_pipeline
                        )  # This triggers initialization and logging
                        if self._query_pipeline:
                            logger.info(
                                f"Initialized query pipeline for KB '{self.name}' with {len(self._query_pipeline.processors)} processors"
                            )
                    except Exception as e:
                        logger.warning(
                            f"Failed to initialize query pipeline for KB '{self.name}': {e}"
                        )

                self._initialized = True
                logger.info(f"Initialized knowledge base: {self.name}")
            except Exception as e:
                logger.error(
                    f"Failed to initialize knowledge base '{self.name}': {e}",
                    exc_info=True,
                )
                raise

    async def build_or_load(self):
        """
        Loads the vector DB from cache if valid, otherwise builds it from source.
        """
        # Handle empty-source gracefully: initialize empty index and return
        if not self.source_paths:
            self._source = None
            self._vector_db = self._create_vector_db()
            logger.info(
                f"Knowledge base '{self.name}' has no source documents; initialized empty index."
            )
            return

        cache_path = self._get_cache_path()
        if self._is_cache_valid():
            logger.info(f"Loading knowledge base '{self.name}' from cache.")
            await self.vector_db.load(cache_path)
        else:
            logger.info(f"Building knowledge base '{self.name}' from source...")
            docs_to_embed: list[BaseDocument] = []

            # Ensure a fresh source and fresh vector DB on rebuild
            self._source = self._create_source()
            self._vector_db = self._create_vector_db()

            # Load documents from source
            source_loader = self.source.load()
            async for doc in source_loader:  # type: ignore
                docs_to_embed.append(doc)

            if docs_to_embed:
                # Apply contextual processing if enabled
                final_docs = await self._apply_contextual_processing(docs_to_embed)

                contents = [doc.content for doc in final_docs]
                # Ensure embedder is ready
                try:
                    await self.embedder.initialize()  # type: ignore[attr-defined]
                except Exception:
                    pass
                embeddings = await self.embedder.embed_documents(contents)
                title_embeddings = None
                additional_field_embeddings: dict[str, list[list[float]]] = {}
                if self.enable_multi_vector:
                    titles = []
                    for d in final_docs:
                        t = (
                            d.metadata.get("title")
                            or d.metadata.get("section_title")
                            or ""
                        )
                        titles.append(t)
                    try:
                        title_embeddings = await self.embedder.embed_documents(titles)
                    except Exception:
                        title_embeddings = None

                    # Generic fields
                    for field in self.multi_vector_fields:
                        if field in ("title", "section_title"):
                            continue
                        values = [d.metadata.get(field, "") for d in final_docs]
                        try:
                            field_embs = await self.embedder.embed_documents(values)
                            additional_field_embeddings[field] = field_embs
                        except Exception:
                            continue

                await self.vector_db.add_documents(
                    final_docs,
                    embeddings,
                    title_embeddings=title_embeddings,
                    additional_field_embeddings=additional_field_embeddings or None,
                )
                await self.vector_db.save(cache_path)
                logger.info(
                    f"Knowledge base '{self.name}' built and cached successfully."
                )
            else:
                # No documents: ensure empty index state and mark as ready
                self._vector_db = self._create_vector_db()
                logger.info(
                    f"Knowledge base '{self.name}' has no source documents; initialized empty index."
                )

    # --- Incremental update helpers ---
    async def append_files(self, new_paths: list[str]) -> None:
        if not new_paths:
            return
        self.source_paths.extend([p for p in new_paths if p not in self.source_paths])
        # Force fresh source to pick up new files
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

    async def _apply_contextual_processing(
        self, documents: list[BaseDocument]
    ) -> list[BaseDocument]:
        """
        Apply contextual processing to documents if enabled.

        This groups chunks by document and generates contextual information
        for each chunk using the full document content.
        """
        if not self.enable_contextual_retrieval or not self.contextual_processor:
            return documents

        logger.info(f"Applying contextual retrieval to {len(documents)} chunks")

        try:
            # Group chunks by source document
            doc_groups = {}
            for doc in documents:
                source_file = doc.metadata.get("source_file", "unknown")
                if source_file not in doc_groups:
                    doc_groups[source_file] = {"chunks": [], "content": ""}
                doc_groups[source_file]["chunks"].append(doc)

                # Try to get original document content from metadata
                original_content = doc.metadata.get("original_document_content")
                if original_content and not doc_groups[source_file]["content"]:
                    doc_groups[source_file]["content"] = original_content

            # Process each document group
            contextualized_docs = []

            for source_file, group_data in doc_groups.items():
                chunks = group_data["chunks"]
                document_content = group_data["content"]

                # If we don't have full document content, reconstruct from chunks
                if not document_content:
                    # Sort chunks by chunk_number to reconstruct document order
                    sorted_chunks = sorted(
                        chunks, key=lambda x: x.metadata.get("chunk_number", 0)
                    )
                    document_content = "\n\n".join(
                        [chunk.content for chunk in sorted_chunks]
                    )
                    logger.debug(
                        f"Reconstructed document content from {len(sorted_chunks)} chunks for {source_file}"
                    )

                if document_content:
                    try:
                        # Process chunks with contextual information
                        processed_chunks = (
                            await self.contextual_processor.process_document(
                                document_content=document_content,
                                chunks=chunks,
                                document_id=source_file,
                            )
                        )
                        contextualized_docs.extend(processed_chunks)

                        # Show cost estimate for user awareness
                        if len(chunks) > 5:  # Only for larger documents
                            cost_info = self.contextual_processor.get_cost_estimate(
                                num_chunks=len(chunks),
                                avg_document_tokens=len(document_content.split())
                                * 1.3,  # Rough token estimate
                            )
                            logger.info(
                                f"Processed {len(chunks)} chunks for {source_file}. "
                                f"Estimated cost: ${cost_info['estimated_cost_usd']:.4f}"
                            )

                    except Exception as e:
                        logger.error(
                            f"Failed to process document {source_file} with contextual retrieval: {e}"
                        )
                        # Fall back to original chunks
                        contextualized_docs.extend(chunks)
                else:
                    logger.warning(
                        f"No document content available for contextual processing: {source_file}"
                    )
                    contextualized_docs.extend(chunks)

            logger.info(
                f"Contextual processing completed. Processed {len(contextualized_docs)} chunks"
            )
            return contextualized_docs

        except Exception as e:
            logger.error(
                f"Error in contextual processing, falling back to original documents: {e}"
            )
            return documents

    async def search(
        self,
        query: str,
        # Core search parameters
        top_k: int | None = None,
        similarity_threshold: float | None = None,
        search_type: str | SearchType | None = None,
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
        filter_by_document_type: str | None = None,
        filter_by_author: str | None = None,
        filter_by_date_range: tuple | None = None,
        filter_by_language: str | None = None,
        filter_by_file_size_range: tuple | None = None,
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
        """
        Search the knowledge base and return matching documents.

        This method now uses a clean, orchestrated architecture that separates
        concerns into focused components for better maintainability and testing.

        Args:
            query: Search query string
            top_k: Maximum number of results (uses instance default if None)
            similarity_threshold: Minimum similarity score (uses instance default if None)
            search_type: Type of search - "semantic", "keyword", or "hybrid"
            enable_query_rewrite: Override KB-level query rewriting setting
            enable_query_expansion: Expand query with related terms using LLM
            enable_hyde: Use HyDE (Hypothetical Document Embeddings) technique
            enable_surrounding_chunks: Include surrounding chunks in results
            neighboring_chunks_count: Number of neighboring chunks around each match
            enable_query_processors: Use modular query processing pipeline
            query_processor_config: Configuration for query processors
            metadata_filters: Base metadata filters to apply
            filter_by_document_type: Filter by document type
            filter_by_author: Filter by document author
            filter_by_date_range: Filter by date range (start, end)
            filter_by_language: Filter by document language
            filter_by_file_size_range: Filter by file size range (min, max)
            enable_mmr: Enable Maximal Marginal Relevance to reduce near-duplicates
            mmr_lambda: MMR balance between relevance (1.0) and diversity (0.0)
            **kwargs: Additional search parameters

        Returns:
            List of matching documents with enriched metadata

        Raises:
            SearchError: If search fails with specific context
            ValueError: If parameters are invalid

        Example:
            >>> results = await kb.search(
            ...     "machine learning algorithms",
            ...     top_k=10,
            ...     search_type="hybrid",
            ...     enable_query_expansion=True,
            ...     filter_by_author="John Doe"
            ... )
        """
        # Create search request with all parameters
        request = SearchRequest(
            query=query,
            top_k=top_k or self.top_k,
            similarity_threshold=(
                similarity_threshold
                if similarity_threshold is not None
                else self.similarity_threshold
            ),
            search_type=search_type or self.search_type,
            enable_query_rewrite=enable_query_rewrite,
            enable_query_expansion=enable_query_expansion,
            enable_hyde=enable_hyde,
            enable_surrounding_chunks=enable_surrounding_chunks,
            neighboring_chunks_count=neighboring_chunks_count,
            enable_query_processors=enable_query_processors,
            query_processor_config=query_processor_config,
            metadata_filters=metadata_filters,
            filter_by_document_type=filter_by_document_type,
            filter_by_author=filter_by_author,
            filter_by_date_range=filter_by_date_range,
            filter_by_language=filter_by_language,
            filter_by_file_size_range=filter_by_file_size_range,
            additional_params={
                **(kwargs or {}),
                **({"filters_sql": filters_sql} if filters_sql is not None else {}),
                **({"rerank": rerank} if rerank is not None else {}),
                **(
                    {"reranker_model": reranker_model}
                    if reranker_model is not None
                    else {}
                ),
                **({"alpha": alpha} if alpha is not None else {}),
                **({"rrf_k": rrf_k} if rrf_k is not None else {}),
                **(
                    {"freshness_boost": freshness_boost}
                    if freshness_boost is not None
                    else {}
                ),
                **(
                    {"freshness_half_life_days": freshness_half_life_days}
                    if freshness_half_life_days is not None
                    else {}
                ),
                # Apply KB-level defaults if not provided
                **(
                    {
                        "title_alpha": (
                            title_alpha
                            if title_alpha is not None
                            else self.default_title_alpha
                        )
                    }
                    if (title_alpha is not None or self.default_title_alpha is not None)
                    else {}
                ),
                **(
                    {
                        "field_alphas": (
                            field_alphas
                            if field_alphas is not None
                            else (self.default_field_alphas or None)
                        )
                    }
                    if (field_alphas is not None or self.default_field_alphas)
                    else {}
                ),
            },
        )

        # Execute search using the orchestrator
        async with self._init_lock:
            if not self._search_orchestrator:
                # Fallback: initialize if not already done
                await self.initialize()
            # Ensure orchestrator exists even if KB was pre-initialized without it
            if not self._search_orchestrator:
                self._search_orchestrator = SearchOrchestrator(self)

        response = await self._search_orchestrator.search(request)

        # Apply Maximal Marginal Relevance for diversity control if enabled
        if enable_mmr and response.results:
            try:
                from framework.knowledge.mixins.result_fusion import (
                    apply_maximal_marginal_relevance,
                )

                # Get query embedding for MMR calculation
                query_embedding = None
                if hasattr(self, "_embedder") and self._embedder:
                    try:
                        query_embedding = await self._embedder.embed_texts([query])
                        if query_embedding:
                            query_embedding = query_embedding[0]
                    except Exception as e:
                        logger.warning(f"Failed to get query embedding for MMR: {e}")

                if query_embedding:
                    # Convert Document results to (Document, score) tuples
                    results_with_scores = [
                        (doc, getattr(doc, "score", 1.0)) for doc in response.results
                    ]

                    # Apply MMR
                    mmr_results = await apply_maximal_marginal_relevance(
                        results_with_scores,
                        query_embedding,
                        lambda_param=mmr_lambda,
                        top_k=top_k,
                    )

                    # Convert back to Document objects with updated scores
                    response.results = [doc for doc, _ in mmr_results]

                    logger.debug(
                        f"Applied MMR with lambda={mmr_lambda}, reduced to {len(response.results)} results"
                    )
                else:
                    logger.warning(
                        "Could not get query embedding for MMR, skipping diversity control"
                    )

            except Exception as e:
                logger.warning(
                    f"MMR processing failed: {e}, continuing with original results"
                )

        return response.results

    async def _expand_query(self, query: str) -> str:
        """
        Expand query with related terms using semantic similarity.

        This implementation uses a simple approach of generating query variations
        and selecting the most comprehensive one.
        """
        try:
            # Get LLM service directly from ServiceRegistry
            from ..llm.llm_service import LLMService  # Lazy import to avoid circular dependency
            llm_service = ServiceRegistry.get("llm_service", LLMService)

            # Use LLM to expand the query with related terms
            expansion_prompt = f"""
            Expand the following search query with related terms and concepts that would help find relevant documents.
            Return only the expanded query, no explanations.
            
            Original query: {query}
            
            Expanded query:"""

            completion = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": expansion_prompt}],
                model="gpt-4o-mini",
                temperature=0.3,
                stream=False,
            )

            if completion and hasattr(completion, "choices") and completion.choices:
                expanded_query = completion.choices[0].message.content.strip()

                # If expansion looks reasonable, use it; otherwise fall back to original
                if (
                    expanded_query
                    and len(expanded_query) > len(query)
                    and len(expanded_query) < len(query) * 3
                ):
                    logger.debug(f"Query expanded from '{query}' to '{expanded_query}'")
                    return expanded_query
                else:
                    logger.debug(
                        "Query expansion produced invalid result, using original query"
                    )
                    return query
            else:
                logger.debug(
                    "LLM service returned invalid completion for query expansion"
                )
                return query

        except Exception as e:
            logger.warning(f"Error during query expansion: {e}")
            return query

    async def _apply_hyde(self, original_query: str, current_query: str) -> str:
        """
        Apply HyDE (Hypothetical Document Embeddings) technique.

        Generate a hypothetical answer to the query and use it to improve retrieval.
        """
        try:
            # Get LLM service directly from ServiceRegistry
            from ..llm.llm_service import LLMService  # Lazy import to avoid circular dependency
            llm_service = ServiceRegistry.get("llm_service", LLMService)

            # Generate hypothetical document that would answer the query
            hyde_prompt = f"""
            Write a brief, factual passage that would answer the following question.
            Write as if you're from a relevant document or knowledge source.
            Keep it concise but informative (2-3 sentences).
            
            Question: {original_query}
            
            Hypothetical passage:"""

            completion = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": hyde_prompt}],
                model="gpt-4o-mini",
                temperature=0.3,
                stream=False,
            )

            if completion and hasattr(completion, "choices") and completion.choices:
                hypothetical_doc = completion.choices[0].message.content.strip()

                # Combine original query with hypothetical document for better retrieval
                if hypothetical_doc and len(hypothetical_doc) > 20:
                    combined_query = f"{current_query} {hypothetical_doc}"
                    logger.debug(
                        f"HyDE applied: generated hypothetical document of {len(hypothetical_doc)} characters"
                    )
                    return combined_query
                else:
                    logger.debug(
                        "HyDE generated insufficient content, using original query"
                    )
                    return current_query
            else:
                logger.debug("LLM service returned invalid completion for HyDE")
                return current_query

        except Exception as e:
            logger.warning(f"Error during HyDE processing: {e}")
            return current_query

    async def search_multiple_queries(
        self, queries: list[str], **kwargs
    ) -> list[Document]:
        """
        Search with multiple queries, merge and deduplicate results.

        Args:
            queries: List of search queries
            **kwargs: Search parameters passed to each search

        Returns:
            Merged and deduplicated results from all queries
        """
        all_results = []
        for query in queries:
            results = await self.search(query, **kwargs)
            all_results.extend(results)
        return self._deduplicate_results(all_results)

    def _apply_reciprocal_rank_fusion(
        self, all_results: list[tuple], k: float = 60.0
    ) -> list[tuple]:
        """
        Apply Reciprocal Rank Fusion (RRF) to merge results from multiple queries.

        RRF is a robust rank aggregation method that combines rankings from different
        retrieval methods by using the reciprocal of their ranks.

        Args:
            all_results: List of (doc, score, source_query) tuples
            k: RRF parameter (typically 60)

        Returns:
            List of (doc, score) tuples with RRF scores
        """
        if not all_results:
            return []

        # Group results by source query to create separate rankings
        query_rankings = {}
        for doc, score, source_query in all_results:
            if source_query not in query_rankings:
                query_rankings[source_query] = []
            query_rankings[source_query].append((doc, score))

        # Sort each query's results by score (descending)
        for query in query_rankings:
            query_rankings[query].sort(key=lambda x: x[1], reverse=True)

        # Build document universe and calculate RRF scores
        doc_universe = {}  # doc_id -> Document
        rrf_scores = {}  # doc_id -> RRF score

        for query, ranked_results in query_rankings.items():
            for rank, (doc, score) in enumerate(ranked_results, 1):  # rank starts at 1
                doc_id = doc.id  # Use document.id for deduplication, not object id

                # Store document (first occurrence)
                if doc_id not in doc_universe:
                    doc_universe[doc_id] = doc

                # Calculate RRF contribution: 1 / (k + rank)
                rrf_contribution = 1.0 / (k + rank)

                if doc_id not in rrf_scores:
                    rrf_scores[doc_id] = 0.0
                rrf_scores[doc_id] += rrf_contribution

        # Create final results with RRF scores
        final_results = []
        for doc_id, rrf_score in rrf_scores.items():
            doc = doc_universe[doc_id]
            final_results.append((doc, rrf_score))

        # Sort by RRF score (descending)
        final_results.sort(key=lambda x: x[1], reverse=True)

        logger.debug(
            f"RRF merged {len(all_results)} results from {len(query_rankings)} queries into {len(final_results)} unique results"
        )
        return final_results

    def _deduplicate_results(self, documents: list[Document]) -> list[Document]:
        """Remove duplicate documents based on content similarity."""
        if not documents:
            return []

        seen_content = set()
        unique_docs = []

        for doc in documents:
            content_hash = hash(doc.content.strip().lower())
            if content_hash not in seen_content:
                seen_content.add(content_hash)
                unique_docs.append(doc)

        return unique_docs

    def to_dict(self) -> dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display."""
        # Determine backend support for multi-vector features
        try:
            vector_db = self.vector_db
            multi_backend_supported = isinstance(vector_db, (FaissVectorDB, PGVectorDB))
        except Exception:
            multi_backend_supported = False

        multi_vector_effective = bool(
            getattr(self, "enable_multi_vector", False) and multi_backend_supported
        )
        return {
            "name": self.name,
            "description": self.description,
            "tags": self.tags,
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            "animation_type": getattr(self, "animation_type", None),
            # Core search configuration at top level
            "search_type": self.search_type.value,
            "top_k": self.top_k,
            "similarity_threshold": self.similarity_threshold,
            "vector_db_type": self.vector_db_type,
            # Source configuration at top level
            "source_type": self.source_type,
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
            # Capabilities for frontend
            "capabilities": {
                "search_types": ["semantic", "keyword", "hybrid"],
                "features": {
                    "reranking": self.enable_reranking,
                    "query_rewriting": self.enable_query_rewriting,
                    "query_expansion": True,
                    "hyde": True,
                    "surrounding_chunks": True,
                    "llm_metadata_enrichment": self.enable_llm_enrichment,
                    "multi_vector": multi_vector_effective,
                },
            },
            # Multi-vector configuration for UI forms
            "multi_vector": {
                "enabled": multi_vector_effective,
                "fields": list(getattr(self, "multi_vector_fields", [])),
                "default_title_alpha": getattr(self, "default_title_alpha", None),
                "default_field_alphas": getattr(self, "default_field_alphas", {}),
            },
            # Preset if set
            "retrieval_preset": getattr(self, "retrieval_preset", None),
        }

    def __str__(self) -> str:
        """String representation of the knowledge base."""
        return (
            f"KnowledgeBase(name='{self.name}', search_type='{self.search_type.value}')"
        )

    def __repr__(self) -> str:
        """Detailed string representation."""
        return f"KnowledgeBase(name='{self.name}', description='{self.description}', group='{self.group}')"

    def get_stats(self) -> dict[str, Any]:
        """Get comprehensive statistics for this knowledge base."""
        try:
            stats = {
                "total_documents": 0,
                "total_chunks": 0,
                "status": "unknown",
                "initialized": self._initialized,
                "last_updated": self.source_info.get("last_updated"),
                "index_size_mb": 0.0,
                "avg_chunk_size": 0,
                "created_at": None,
                "updated_at": None,
            }

            # Get document count from vector database if available
            if self._initialized and self._vector_db:
                try:
                    # Try different ways to get document count based on VDB type
                    if hasattr(self._vector_db, "doc_map"):
                        doc_map = getattr(self._vector_db, "doc_map", None)
                        if doc_map:
                            all_docs = list(doc_map.values())
                            stats["total_documents"] = len(all_docs)
                            stats["total_chunks"] = len(all_docs)

                            if all_docs:
                                total_content_length = sum(
                                    len(doc.content) for doc in all_docs
                                )
                                stats["avg_chunk_size"] = total_content_length // len(
                                    all_docs
                                )
                                stats["index_size_mb"] = round(
                                    total_content_length / (1024 * 1024), 2
                                )

                    elif hasattr(self._vector_db, "index"):
                        # FAISS index
                        index = getattr(self._vector_db, "index", None)
                        if index and hasattr(index, "ntotal"):
                            stats["total_documents"] = index.ntotal
                            stats["total_chunks"] = index.ntotal

                    elif hasattr(self._vector_db, "collection"):
                        # ChromaDB collection
                        try:
                            collection = getattr(self._vector_db, "collection", None)
                            if collection and hasattr(collection, "count"):
                                count_result = collection.count()
                                stats["total_documents"] = count_result
                                stats["total_chunks"] = count_result
                        except Exception:
                            pass

                    stats["status"] = "ready"
                except Exception as e:
                    logger.warning(f"Error getting stats from vector DB: {e}")
                    stats["status"] = "error"
            else:
                stats["status"] = "not_initialized"

            # Populate created_at/updated_at from filesystem when possible
            try:
                from pathlib import Path as _Path

                kb_dir = _Path("uploads/knowledge_bases") / self.name
                cache_dir = _Path(self.cache_dir)
                candidates = []
                if kb_dir.exists():
                    candidates.append(kb_dir)
                if cache_dir.exists():
                    candidates.append(cache_dir)
                created_ts = None
                updated_ts = None
                import datetime as _dt

                for p in candidates:
                    try:
                        stat = p.stat()
                        ctime = getattr(stat, "st_ctime", None)
                        mtime = getattr(stat, "st_mtime", None)
                        if ctime:
                            dt = _dt.datetime.fromtimestamp(
                                ctime, _dt.timezone.utc
                            ).isoformat()
                            created_ts = created_ts or dt
                        if mtime:
                            dtm = _dt.datetime.fromtimestamp(
                                mtime, _dt.timezone.utc
                            ).isoformat()
                            updated_ts = updated_ts or dtm
                    except Exception:
                        continue
                stats["created_at"] = created_ts or stats.get("last_updated")
                stats["updated_at"] = updated_ts or stats.get("last_updated")
            except Exception:
                pass

            return stats

        except Exception as e:
            logger.error(
                f"Error getting stats for KB '{self.name}': {e}", exc_info=True
            )
            return {
                "total_documents": 0,
                "total_chunks": 0,
                "status": "error",
                "initialized": False,
                "error": str(e),
            }

    # ===================================================================
    # Registry Methods
    # ===================================================================

    @classmethod
    async def register(
        cls, knowledge_base: "KnowledgeBase", auto_initialize: bool = True
    ) -> None:
        """Register a knowledge base in the global registry."""
        # Initialize lock if needed
        if cls._lock is None:
            cls._lock = asyncio.Lock()

        async with cls._lock:
            # Store by ID as primary key
            kb_id = knowledge_base.id
            kb_name = knowledge_base.name

            if kb_id in cls._knowledge_bases:
                logger.warning(
                    f"Knowledge base ID '{kb_id}' already registered, overwriting"
                )

            if kb_name in cls._name_to_id:
                old_id = cls._name_to_id[kb_name]
                if old_id != kb_id:
                    logger.warning(
                        f"Knowledge base name '{kb_name}' was mapped to different ID, updating mapping"
                    )

            cls._knowledge_bases[kb_id] = knowledge_base
            cls._name_to_id[kb_name] = kb_id

            if auto_initialize and hasattr(knowledge_base, "initialize"):
                try:
                    await knowledge_base.initialize()
                    logger.debug(f"Initialized knowledge base: {kb_name} (ID: {kb_id})")
                except Exception as e:
                    logger.warning(
                        f"Failed to initialize knowledge base '{kb_name}': {e}"
                    )

            logger.info(f"Registered knowledge base: {kb_name} (ID: {kb_id})")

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

        for id, kb in cls._knowledge_bases.items():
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

    # ===================================================================
    # Discovery API
    # ===================================================================

    @classmethod
    def list(cls, search_params: dict[str, str] | None = None) -> list["KnowledgeBase"]:
        """
        List all knowledge bases with optional filtering.

        Args:
            search_params: Optional filtering parameters:
                - 'name': Filter by knowledge base name (substring match)
                - 'description': Filter by description (substring match)
                - 'tags': Filter by tags (comma-separated list)
                - 'group': Filter by group (exact match)

        Returns:
            List of KnowledgeBase instances

        Examples:
            # Get all knowledge bases
            all_kbs = KnowledgeBase.list()

            # Filter by name
            docs_kbs = KnowledgeBase.list(search_params={'name': 'documentation'})

            # Filter by tags
            ai_kbs = KnowledgeBase.list(search_params={'tags': 'ai,machine-learning'})

            # Multiple filters
            filtered = KnowledgeBase.list(search_params={
                'name': 'docs',
                'group': 'Internal Knowledge'
            })
        """
        # Start with all knowledge bases from class storage
        all_kbs = cls.get_all()

        if not search_params:
            return all_kbs

        filtered_kbs = all_kbs

        # Apply name filter
        if "name" in search_params:
            name_filter = search_params["name"].lower()
            filtered_kbs = [kb for kb in filtered_kbs if name_filter in kb.name.lower()]

        # Apply description filter
        if "description" in search_params:
            desc_filter = search_params["description"].lower()
            filtered_kbs = [
                kb for kb in filtered_kbs if desc_filter in kb.description.lower()
            ]

        # Apply tags filter
        if "tags" in search_params:
            tag_filters = [
                tag.strip().lower() for tag in search_params["tags"].split(",")
            ]
            filtered_kbs = [
                kb
                for kb in filtered_kbs
                if kb.tags
                and any(
                    any(tag_filter in kb_tag.lower() for kb_tag in kb.tags)
                    for tag_filter in tag_filters
                )
            ]

        # Apply group filter
        if "group" in search_params:
            group_filter = search_params["group"]
            filtered_kbs = [kb for kb in filtered_kbs if kb.group == group_filter]

        return filtered_kbs

    @classmethod
    def get(cls, id: str) -> Optional["KnowledgeBase"]:
        """
        Get a specific knowledge base by ID or name.

        Args:
            knowledge_base_id: The knowledge base ID or name

        Returns:
            KnowledgeBase instance or None if not found

        Examples:
            # Get by ID (preferred)
            kb = KnowledgeBase.get('550e8400-e29b-41d4-a716-446655440000')
            # Get by name (backward compatibility)
            kb = KnowledgeBase.get('technical_docs')
            if kb:
                logger.debug(f"Found KB: {kb.name} (ID: {kb.id})")
        """
        # Try by ID first (preferred method)
        kb = cls.get_by_id(id)
        if kb is not None:
            return kb

        # Fallback to name lookup for backward compatibility
        return cls.get_by_name(id)
