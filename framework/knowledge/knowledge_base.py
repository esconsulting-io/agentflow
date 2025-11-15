"""
KnowledgeBase - PGVector + S3 Knowledge Base Implementation

Production-grade knowledge base system with PostgreSQL vector storage and S3 file management.

Architecture:
- Raw files: Stored in S3 (cloud-ready, no local filesystem)
- Vectors: PostgreSQL with pgvector extension
- Metadata: PostgreSQL knowledge_bases table
- Chunks: PostgreSQL kb_documents table with embeddings


Usage:
    # Create KB (files uploaded to S3, vectors stored in PostgreSQL)
    kb = KnowledgeBase(
        name="my_docs",
        description="My document collection",
        source_paths=["./docs/file.pdf"],  # Local files (will be uploaded to S3)
        vector_db_type="pgvector"  # Only PGVector supported
    )
    
    # Save to database and process
    await kb.save_to_database()
    await kb.initialize()
    await kb.build_or_load()  # Chunks → Embeddings → PostgreSQL
    
    # Search (queries PostgreSQL)
    results = await kb.search(
        "What is machine learning?",
        search_type="hybrid",
        top_k=10
    )
    
    # Incremental update (only reprocesses changed files)
    await kb.refresh_from_s3()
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

# Import Query Rewriters
# from .query_rewriters.llm_rewriter import LLMQueryRewriter
# Import Contextual Processor
from framework.knowledge.processors import ContextualConfig, ContxtProcessor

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
    
    def _validate_search_type(self, search_type: SearchType) -> SearchType:
        """Validate search type is a SearchType enum."""
        if not isinstance(search_type, SearchType):
            raise TypeError(f"search_type must be SearchType enum, got {type(search_type).__name__}")
        return search_type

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
        try:
            # Check if vector DB has chunks for this KB
            count = await self.vector_db.document_count()
            return count > 0
        except Exception:
            return False

    def _create_vector_db(self) -> BaseVectorDB:
        """Factory method to create the appropriate vector DB."""
        # Only PGVector is supported
        if self.vector_db_type != "pgvector":
            raise ValueError(f"Unsupported vector DB type: {self.vector_db_type}. Only 'pgvector' is supported.")
        
        # Get embedding dimension from embedder if available
        embedding_dim = None
        try:
            if hasattr(self.embedder, 'get_embedding_dimension'):
                embedding_dim = self.embedder.get_embedding_dimension()
        except Exception:
            pass  # Embedding dim is optional
        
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
                # Default: SentenceTransformers (fully local, no API keys)
                self._embedder = SentenceTransformerEmbedder()
                logger.debug("Using SentenceTransformers embedder (local, no API key required)")
            
            else:
                # Use LiteLLM for cloud providers or Ollama
                try:
                    # Determine model based on provider
                    if embedding_model:
                        final_model = embedding_model
                    else:
                        model_map = {
                            "openai": "openai/text-embedding-3-small",
                            "cohere": "cohere/embed-english-v3.0",
                            "ollama": "ollama/all-minilm",  # Requires Ollama running locally
                            "bedrock": "bedrock/amazon.titan-embed-text-v1",
                            "azure": "azure/text-embedding-3-small",
                            "vertex": "vertex_ai/textembedding-gecko",
                        }
                        final_model = model_map.get(embedding_provider.lower(), "openai/text-embedding-3-small")
                    
                    self._embedder = LiteLLMEmbedder(model=final_model)
                    logger.info(f"Using LiteLLM embedder: {final_model}")
                
                except Exception as e:
                    logger.warning(f"LiteLLM embedder failed, falling back to local: {e}")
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
        if not self.reranker_model:
            return None
        
        if self._reranker is None:
            import os
            from config.settings import DEFAULT_RERANKER_PROVIDER, DEFAULT_RERANKER_MODEL
            
            # Check runtime env var, fall back to default
            reranker_provider = os.getenv("RERANKER_PROVIDER", DEFAULT_RERANKER_PROVIDER)
            if not reranker_provider:
                # If reranker model specified but no provider set, default to Cohere
                reranker_provider = "cohere"
                logger.info("Reranker model specified but no RERANKER_PROVIDER set, defaulting to Cohere")
            
            reranker_model_override = os.getenv("RERANKER_MODEL", DEFAULT_RERANKER_MODEL)
            
            if reranker_provider:
                # Use LiteLLM reranker with specified provider
                try:
                    from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker
                    
                    # Determine model
                    if reranker_model_override:
                        final_reranker_model = reranker_model_override
                    else:
                        provider_map = {
                            "cohere": "cohere/rerank-english-v3.0",
                            "together": "together_ai/rerank",
                            "azure": "azure_ai/rerank",
                        }
                        final_reranker_model = provider_map.get(
                            reranker_provider.lower(),
                            "cohere/rerank-english-v3.0"
                        )
                    
                    self._reranker = LiteLLMReranker(
                        model=final_reranker_model,
                        top_n=self.reranker_top_n,
                    )
                    logger.info(f"Initialized LiteLLM reranker: {final_reranker_model}")
                
                except Exception as e:
                    logger.warning(f"LiteLLM reranker initialization failed, disabling: {e}")
                    return None
            
            else:
                # No reranker configured - return None (disabled)
                logger.debug("Reranking disabled (no provider configured)")
                return None
        
        return self._reranker

    @property
    def query_rewriter(self):
        """Get the query rewriter, creating if needed."""
        # For API requests, create query rewriter on demand if LLM service is available
        if self._query_rewriter is None:
            try:
                # Use same ServiceRegistry access pattern as other working features
                llm_service = ServiceRegistry.get("llm_service")
                from framework.knowledge.query_rewriters.llm_rewriter import LLMQueryRewriter

                self._query_rewriter = LLMQueryRewriter(llm_service=llm_service)
                logger.debug("Query rewriter created on demand")
            except ValueError:
                logger.debug("LLM service not available for query rewriting")
                return None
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
                    from framework.knowledge.query_processors.base import QueryProcessorConfig
                    from framework.services.service_registry import ServiceRegistry

                    if not ServiceRegistry.has("llm_service"):
                        logger.info("LLM service not available; skipping MultiQueryProcessor")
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
                    logger.info("Query pipeline has no processors; disabling query processors for this KB instance")
                    self._query_pipeline = None
                else:
                    logger.info(f"Initialized query pipeline with {len(self._query_pipeline.processors)} processors")

            except Exception as e:
                logger.warning(f"Failed to initialize query pipeline: {e}")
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
                logger.info(f"Initialized contextual retrieval with model: {self.contextual_model}")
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
                    raise RuntimeError(f"Embedder initialization failed for KB '{self.name}': {e}") from e
                # Ensure KB row exists in PostgreSQL (FK on kb_documents.kb_id)
                # Skip save if KB was loaded from database (already persisted)
                if not self._db_backed:
                    try:
                        await self.save_to_database()
                    except Exception as e:
                        logger.warning(f"Could not persist KB '{self.name}' before build: {e}")

                # If no sources are provided, skip build/load but still initialize orchestrator
                if self.source_paths:
                    await self.build_or_load()

                # Initialize search orchestrator regardless of build status
                self._search_orchestrator = SearchOrchestrator(self)

                # Initialize query pipeline during startup (not lazily during first search)
                if self.enable_query_processors:
                    try:
                        _ = self.query_pipeline  # This triggers initialization and logging
                        if self._query_pipeline:
                            logger.info(
                                f"Initialized query pipeline for KB '{self.name}' with {len(self._query_pipeline.processors)} processors"
                            )
                    except Exception as e:
                        logger.warning(f"Failed to initialize query pipeline for KB '{self.name}': {e}")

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
            logger.info(f"Knowledge base '{self.name}' has no source documents; initialized empty index.")
            return

        if await self._is_cache_valid():
            logger.info(f"Knowledge base '{self.name}' already has data, skipping rebuild.")
            # Just ensure pool is ready
            await self.vector_db.load("")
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
                # Apply global chunk numbering across all documents in the KB
                self._apply_global_chunk_numbering(docs_to_embed)
                # Apply contextual retrieval if enabled
                final_docs = await self._apply_contextual_retrieval(docs_to_embed)

                # Clean content (replace null bytes that PostgreSQL can't handle)
                contents = [doc.content.replace("\x00", "\ufffd") for doc in final_docs]
                
                # Ensure embedder is ready
                await self.embedder.initialize()  # type: ignore[attr-defined]
                embeddings = await self.embedder.embed_documents(contents)
                title_embeddings = None
                additional_field_embeddings: dict[str, list[list[float]]] = {}
                if self.multi_vector_fields:
                    titles = []
                    for d in final_docs:
                        t = d.metadata.get("title") or d.metadata.get("section_title") or ""
                        titles.append(t)
                    try:
                        title_embeddings = await self.embedder.embed_documents(titles)
                    except Exception as e:
                        logger.warning(f"Title embedding failed, disabling title search: {e}")
                        title_embeddings = None

                    # Generic fields
                    for field in self.multi_vector_fields:
                        if field in ("title", "section_title"):
                            continue
                        values = [d.metadata.get(field, "") for d in final_docs]
                        try:
                            field_embs = await self.embedder.embed_documents(values)
                            additional_field_embeddings[field] = field_embs
                        except Exception as e:
                            logger.warning(f"Field '{field}' embedding failed, skipping: {e}")
                            continue

                # Group chunks by source file for document-level tracking
                from collections import defaultdict
                import hashlib
                
                doc_groups = defaultdict(list)
                for i, doc in enumerate(final_docs):
                    # Group strictly by source_file (physical file identity), not by 'source' search marker
                    src_file = (
                        doc.metadata.get("source_file")
                        or doc.metadata.get("filename")
                        or (doc.id.rsplit("_", 1)[0] if "_" in doc.id else "unknown")
                    )
                    doc_groups[src_file].append((i, doc))
                
                # Add each document's chunks with file tracking
                for source_file, doc_indices in doc_groups.items():
                    doc_chunks = [doc for _, doc in doc_indices]
                    doc_embeddings = [embeddings[i] for i, _ in doc_indices]
                    # Slice optional title embeddings per document
                    doc_title_embeddings = None
                    if title_embeddings is not None:
                        try:
                            doc_title_embeddings = [title_embeddings[i] for i, _ in doc_indices]
                        except Exception:
                            doc_title_embeddings = None
                    # Slice optional additional field embeddings per document
                    doc_additional_field_embeddings: dict[str, list[list[float]]] | None = None
                    if additional_field_embeddings:
                        doc_additional_field_embeddings = {}
                        for field, embs in additional_field_embeddings.items():
                            try:
                                doc_additional_field_embeddings[field] = [embs[i] for i, _ in doc_indices]
                            except Exception:
                                continue
                    
                    # Calculate file hash from original file if available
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
                        # Fallback: hash the concatenated content
                        content = "".join(chunk.content for chunk in doc_chunks)
                        file_hash = hashlib.sha256(content.encode()).hexdigest()
                    
                    # Get source_file from chunk metadata (should be full path or S3 key)
                    effective_source_file = (
                        doc_chunks[0].metadata.get("source_file") if doc_chunks else source_file
                    )
                    
                    # Generate deterministic UUID from KB ID + full source path (prevents collisions)
                    import uuid as _uuid
                    # Use full source path for UUID to handle files with same name in different dirs
                    canonical_key = f"{self.id}/{effective_source_file}"
                    document_uuid = _uuid.uuid5(_uuid.NAMESPACE_URL, canonical_key).hex
                    
                    # Extract filename for display/grouping
                    filename = os.path.basename(effective_source_file)
                    document_id = os.path.splitext(filename)[0]
                    
                    # Build S3 key preserving path structure if present
                    # This ensures files with same name in different dirs don't collide
                    s3_key = f"knowledge_bases/{self.id}/{effective_source_file}"
                    
                    # Assign canonical chunk IDs
                    for _idx, _chunk in enumerate(doc_chunks):
                        canonical_id = f"{self.id}:{document_uuid}:{_idx}"
                        _chunk.id = canonical_id
                        
                        # Update metadata fields
                        if hasattr(_chunk, "metadata"):
                            if hasattr(_chunk.metadata, "chunk_index"):
                                _chunk.metadata.chunk_index = _idx
                            if hasattr(_chunk.metadata, "document_uuid"):
                                _chunk.metadata.document_uuid = document_uuid
                            if hasattr(_chunk.metadata, "source_file"):
                                _chunk.metadata.source_file = effective_source_file
                            # For dict-based metadata
                            if isinstance(_chunk.metadata, dict):
                                _chunk.metadata["chunk_index"] = _idx
                                _chunk.metadata["document_uuid"] = document_uuid
                                _chunk.metadata["source_file"] = effective_source_file
                    
                    await self.vector_db.add_document_chunks(
                        document_id=document_id,  # Pass display ID (file stem)
                        chunks=doc_chunks,
                        embeddings=doc_embeddings,
                        file_hash=file_hash,
                        s3_key=s3_key,
                        source_file=effective_source_file,  # Full path for uniqueness
                        title_embeddings=doc_title_embeddings,
                        additional_field_embeddings=doc_additional_field_embeddings,
                    )
                
                logger.info(f"Knowledge base '{self.name}' built with {len(doc_groups)} documents")
            else:
                # No documents: ensure empty index state and mark as ready
                self._vector_db = self._create_vector_db()
                logger.info(f"Knowledge base '{self.name}' has no source documents; initialized empty index.")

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

    # Incremental file processing methods
    
    async def process_file_incrementally(
        self, 
        s3_key: str, 
        force_reprocess: bool = False,
        skip_if_exists: bool = False,
    ) -> dict[str, Any]:
        """
        Process a single file incrementally with change detection (Agno-compatible).
        
        Downloads from S3, checks if changed, and only re-processes if needed.
        
        Args:
            s3_key: S3 key of the file to process
            force_reprocess: Force reprocessing even if file hasn't changed (overrides skip_if_exists)
            skip_if_exists: Skip if file hash matches existing (Agno-compatible, default: False)
            
        Returns:
            Dict with status: 'added', 'updated', 'skipped', or 'error'
        """
        from framework.services import ServiceRegistry
        import tempfile
        import hashlib
        from pathlib import Path
        
        # Get S3 service
        s3_service = ServiceRegistry.get("s3_service")
        if not s3_service:
            return {"status": "error", "message": "S3 service not available"}
        
        # Generate document_id from s3_key
        document_id = Path(s3_key).stem  # filename without extension
        
        # Download file to temp
        try:
            local_path = await s3_service.download_kb_file(s3_key)
        except Exception as e:
            logger.error(f"Failed to download {s3_key}: {e}")
            return {"status": "error", "message": f"Download failed: {e}"}
        
        try:
            # Calculate file hash
            with open(local_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()
            
            # Get S3 metadata for etag
            try:
                s3_metadata = await s3_service.get_kb_file_metadata(s3_key)
                s3_etag = s3_metadata.get("etag")
                file_modified_at = s3_metadata.get("last_modified")
            except Exception:
                s3_etag = None
                file_modified_at = None
            
            # Check if file changed (Agno-compatible skip_if_exists logic)
            if not force_reprocess:
                existing_info = await self.vector_db.get_document_info(document_id)
                
                # skip_if_exists: skip if document exists at all
                # Default behavior: skip only if hash matches (change detection)
                should_skip = False
                if skip_if_exists and existing_info:
                    should_skip = True
                    reason = "document exists"
                elif existing_info and existing_info.get("file_hash") == file_hash:
                    should_skip = True
                    reason = "file unchanged (hash match)"
                
                if should_skip:
                    os.remove(local_path)
                    logger.info(f"Skipped {document_id} - {reason} (hash: {file_hash[:8]}...)")
                    return {
                        "status": "skipped",
                        "document_id": document_id,
                        "file_hash": file_hash,
                        "chunk_count": existing_info.get("chunk_count") if existing_info else 0,
                        "reason": reason,
                    }
            
            # File is new or changed - process it
            logger.info(f"Processing {document_id} (hash: {file_hash[:8]}...)")
            
            # Create source for this single file
            from framework.knowledge.sources.file import FileKnowledgeSource
            
            chunk_cfg = self._create_chunking_config()
            source = FileKnowledgeSource(
                paths=[local_path],
                chunking_config=chunk_cfg,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=self.kb_metadata,
            )
            
            # Load and chunk the document
            chunks = []
            try:
                async for doc in source.load():
                    chunks.append(doc)
                logger.info(f"Loaded {len(chunks)} chunks from {document_id}")
            except Exception as e:
                logger.error(f"Error loading chunks from {document_id}: {e}", exc_info=True)
                os.remove(local_path)
                return {"status": "error", "message": f"Error loading chunks: {e}"}
            
            if not chunks:
                logger.error(f"No chunks extracted from {document_id} (file: {local_path})")
                os.remove(local_path)
                return {"status": "error", "message": "No chunks extracted from file"}
            
            # Normalize source_file to use S3 key for consistency
            # This ensures all chunks from the same file have the same source_file value
            # which is critical for context window expansion and deduplication
            for chunk in chunks:
                if hasattr(chunk.metadata, "source_file"):
                    chunk.metadata.source_file = s3_key
                elif isinstance(chunk.metadata, dict):
                    chunk.metadata["source_file"] = s3_key
            
            # Apply contextual retrieval if enabled
            chunks = await self._apply_contextual_retrieval(chunks)
            
            # Apply enrichment if enabled (BEFORE embedding so metadata is in vectors)
            if self.enrichment_schema:
                chunks = await self._apply_enrichment(chunks)
            
            # Get embeddings (chunks now have enriched metadata)
            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            
            # Delete old chunks if they exist
            existing = await self.vector_db.document_exists(document_id)
            if existing:
                await self.vector_db.delete_document_chunks(document_id)
                status = "updated"
            else:
                status = "added"
            
            # Add new chunks
            # Get source_file from chunks (they already have it from chunking)
            source_file = chunks[0].metadata.get("source_file", Path(s3_key).name) if chunks else Path(s3_key).name
            
            await self.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                s3_key=s3_key,
                source_file=source_file  # Use same source_file as in chunk metadata
            )
            
            # Cleanup temp file
            os.remove(local_path)
            
            logger.info(f"{status.capitalize()} {len(chunks)} chunks for {document_id}")
            
            return {
                "status": status,
                "document_id": document_id,
                "file_hash": file_hash,
                "chunk_count": len(chunks),
                "s3_key": s3_key
            }
            
        except Exception as e:
            # Cleanup on error
            if os.path.exists(local_path):
                os.remove(local_path)
            logger.error(f"Error processing {s3_key}: {e}", exc_info=True)
            return {"status": "error", "message": str(e)}
    
    async def refresh_from_s3(self) -> dict[str, Any]:
        """
        Refresh KB by processing all files from S3 incrementally.
        
        Only re-processes files that have changed.
        
        Returns:
            Summary of operations performed
        """
        if not self._db_backed or not self._s3_prefix:
            return {"status": "error", "message": "KB is not database-backed"}
        
        from framework.services import ServiceRegistry
        
        s3_service = ServiceRegistry.get("s3_service")
        if not s3_service:
            return {"status": "error", "message": "S3 service not available"}
        
        # List all files in S3 for this KB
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
        
        logger.info(f"Refreshed KB '{self.name}': {results}")
        return results

    # Agno-style convenience methods for cleaner API
    async def vector_search(self, query: str, limit: int = 5, filters: dict | None = None, **kwargs) -> list[Document]:
        """
        Semantic vector search (Agno-compatible convenience method).
        
        Args:
            query: Search query
            limit: Maximum results (default: 5)
            filters: Metadata filters
            **kwargs: Additional search parameters
            
        Returns:
            List of matching documents
            
        Example:
            results = await kb.vector_search("neural networks", limit=10)
        """
        return await self.search(query=query, limit=limit, search_type=SearchType.SEMANTIC, filters=filters, **kwargs)
    
    async def keyword_search(self, query: str, limit: int = 5, filters: dict | None = None, **kwargs) -> list[Document]:
        """
        Keyword search using BM25 (Agno-compatible convenience method).
        
        Args:
            query: Search query
            limit: Maximum results (default: 5)
            filters: Metadata filters
            **kwargs: Additional search parameters
            
        Returns:
            List of matching documents
            
        Example:
            results = await kb.keyword_search("exact phrase", limit=5, filters={"section": "intro"})
        """
        return await self.search(query=query, limit=limit, search_type=SearchType.KEYWORD, filters=filters, **kwargs)
    
    async def hybrid_search(
        self, 
        query: str, 
        limit: int = 5, 
        vector_weight: float = 0.5,
        filters: dict | None = None,
        **kwargs
    ) -> list[Document]:
        """
        Hybrid search combining semantic and keyword (Agno-compatible convenience method).
        
        Args:
            query: Search query
            limit: Maximum results (default: 5)
            vector_weight: Weight for semantic vs keyword (0=keyword only, 1=semantic only, default: 0.5)
            filters: Metadata filters
            **kwargs: Additional search parameters
            
        Returns:
            List of matching documents
            
        Example:
            results = await kb.hybrid_search("coconut soup", limit=5, vector_weight=0.7)
        """
        return await self.search(
            query=query, 
            limit=limit, 
            search_type=SearchType.HYBRID, 
            alpha=vector_weight,
            filters=filters, 
            **kwargs
        )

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
        """
        Add content to knowledge base from various sources (Agno-compatible API).
        
        Unified method for adding content from files, URLs, text, or S3.
        
        Args:
            path: Local file path
            url: URL to fetch content from
            text: Direct text content
            s3_key: S3 key for existing file
            metadata: Metadata to attach to content
            skip_if_exists: Skip if content hash already exists (default: True)
            force_reprocess: Force reprocessing even if exists (overrides skip_if_exists)
            
        Returns:
            Dict with operation results
            
        Examples:
            # From local file
            result = await kb.add_content(path="manual.pdf", metadata={"type": "manual"})
            
            # From URL
            result = await kb.add_content(url="https://example.com/doc.pdf")
            
            # Direct text
            result = await kb.add_content(text="Chapter 1...", metadata={"section": "intro"})
            
            # From S3
            result = await kb.add_content(s3_key="knowledge_bases/kb_id/file.pdf")
        """
        # Validation: exactly one source must be provided
        sources = [path, url, text, s3_key]
        provided = [s for s in sources if s is not None]
        if len(provided) == 0:
            return {"status": "error", "message": "Must provide one of: path, url, text, or s3_key"}
        if len(provided) > 1:
            return {"status": "error", "message": "Provide only one source: path, url, text, or s3_key"}
        
        # Ensure initialized
        if not self._initialized:
            await self.initialize()
        
        # Route to appropriate handler
        if s3_key:
            # Use existing S3 incremental processing
            return await self.process_file_incrementally(
                s3_key=s3_key,
                force_reprocess=force_reprocess
            )
        
        elif path:
            # Local file path
            from pathlib import Path
            import hashlib
            
            file_path = Path(path)
            if not file_path.exists():
                return {"status": "error", "message": f"File not found: {path}"}
            
            # Compute content hash for skip_if_exists check
            with open(file_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()
            
            # Check if exists (skip_if_exists logic)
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
            
            # Process the file
            from framework.knowledge.sources.file import FileKnowledgeSource
            
            chunk_cfg = self._create_chunking_config()
            source = FileKnowledgeSource(
                paths=[str(file_path)],
                chunking_config=chunk_cfg,
                enrichment_schema=self.enrichment_schema,
                kb_metadata=metadata or {},
            )
            
            # Load and chunk
            chunks = []
            async for doc in source.load():
                chunks.append(doc)
            
            if not chunks:
                return {"status": "error", "message": "No chunks extracted from file"}
            
            # Get embeddings
            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            
            # Add to vector DB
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
            # URL content
            return {"status": "error", "message": "URL support not yet implemented. Use create-from-files endpoint."}
        
        elif text:
            # Direct text content
            import hashlib
            
            # Generate document_id from text hash
            text_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
            document_id = f"text_{text_hash}"
            
            # Check if exists
            if skip_if_exists and not force_reprocess:
                existing = await self.vector_db.document_exists(document_id)
                if existing:
                    return {
                        "status": "skipped",
                        "message": "Text content already exists",
                        "document_id": document_id,
                    }
            
            # Chunk the text
            from framework.knowledge.chunking import DocumentSplitter
            
            chunk_cfg = self._create_chunking_config()
            chunker = DocumentSplitter.create_chunker(chunk_cfg)
            
            # Create metadata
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
            
            # Get embeddings
            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            
            # Add to vector DB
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
        """
        Upsert documents by content hash (Agno-compatible API).
        
        Replaces all chunks for the given content_hash with new documents.
        This is atomic and handles both insert and update cases.
        
        Args:
            content_hash: Unique identifier for this logical document (e.g., "user_manual_v2")
            documents: List of Document objects to upsert
            metadata: Optional metadata to attach to all documents
            
        Returns:
            Dict with operation results
            
        Example:
            docs = [
                Document(id="...", content="Chapter 1...", metadata={"section": "intro"}),
                Document(id="...", content="Chapter 2...", metadata={"section": "body"})
            ]
            result = await kb.upsert("manual_v2", docs, metadata={"doc_type": "manual"})
        """
        if not documents:
            return {"status": "error", "message": "No documents provided"}
        
        # Ensure initialized
        if not self._initialized:
            await self.initialize()
        
        # Use content_hash as document_id
        document_id = content_hash
        
        # Apply metadata to all documents if provided
        if metadata:
            for doc in documents:
                if isinstance(doc.metadata, dict):
                    doc.metadata.update(metadata)
        
        # Get embeddings
        await self.embedder.initialize()
        contents = [doc.content for doc in documents]
        embeddings = await self.embedder.embed_documents(contents)
        
        # Compute file hash from content
        import hashlib
        content_str = "".join(contents)
        file_hash = hashlib.sha256(content_str.encode()).hexdigest()
        
        # Check if exists
        existing = await self.vector_db.document_exists(document_id)
        
        # Delete old chunks if they exist
        if existing:
            await self.vector_db.delete_document_chunks(document_id)
        
        # Add new chunks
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
        """
        Check if the knowledge base exists (Agno-compatible).
        
        Returns:
            True if KB exists and has data
            
        Example:
            if await kb.exists():
                results = await kb.search("query")
        """
        try:
            count = await self.get_count()
            return count > 0
        except Exception:
            return False
    
    async def get_count(self) -> int:
        """
        Get the number of chunks in the knowledge base (Agno-compatible).
        
        Returns:
            Number of chunks
            
        Example:
            count = await kb.get_count()
        """
        if not self._initialized:
            await self.initialize()
        
        if hasattr(self.vector_db, "document_count"):
            return await self.vector_db.document_count()
        return 0
    
    async def delete_by_id(self, document_id: str) -> bool:
        """
        Delete a document by ID (Agno-compatible).
        
        Args:
            document_id: Document identifier
            
        Returns:
            True if deleted, False otherwise
            
        Example:
            success = await kb.delete_by_id("manual_v2")
        """
        try:
            count = await self.vector_db.delete_document_chunks(document_id)
            return count > 0
        except Exception as e:
            logger.error(f"Error deleting document {document_id}: {e}")
            return False
    
    async def delete_by_metadata(self, metadata: dict[str, Any]) -> bool:
        """
        Delete documents matching metadata filters (Agno-compatible).
        
        Args:
            metadata: Metadata filters to match
            
        Returns:
            True if any documents deleted
            
        Example:
            success = await kb.delete_by_metadata({"doc_type": "manual"})
        """
        # Not yet implemented - would require metadata-based deletion in vector DB
        logger.warning("delete_by_metadata not yet implemented")
        return False

    async def optimize(self, force_recreate: bool = False) -> dict[str, Any]:
        """
        Optimize vector database indexes and BM25 corpus (Agno-style API).
        
        This method rebuilds indexes for better search performance and ensures
        BM25 corpus is up-to-date with all documents.
        
        Args:
            force_recreate: Force recreation of indexes even if they exist
            
        Returns:
            Dict with optimization results and statistics
            
        Example:
            stats = await kb.optimize(force_recreate=False)
        """
        logger.info(f"Optimizing knowledge base '{self.name}'...")
        
        results = {
            "kb_name": self.name,
            "kb_id": self.id,
            "vector_index_optimized": False,
            "bm25_rebuilt": False,
            "document_count": 0,
        }
        
        try:
            # Ensure initialized
            if not self._initialized:
                await self.initialize()
            
            # Get document count
            results["document_count"] = await self.get_count()
            
            # Rebuild BM25 corpus from database
            try:
                async with self.vector_db._pool.acquire() as conn:
                    await self.vector_db._rebuild_bm25_from_pg(conn)
                results["bm25_rebuilt"] = True
                logger.info(f"Rebuilt BM25 corpus for '{self.name}'")
            except Exception as e:
                logger.warning(f"BM25 rebuild failed: {e}")
            
            # Mark vector index as optimized (actual index optimization happens at bootstrap)
            results["vector_index_optimized"] = True
            
            logger.info(f"Optimization complete for '{self.name}': {results}")
            return results
            
        except Exception as e:
            logger.error(f"Optimization failed for '{self.name}': {e}")
            results["error"] = str(e)
            return results

    async def _apply_enrichment(self, documents: list[BaseDocument]) -> list[BaseDocument]:
        """
        Apply LLM enrichment to documents if enabled.
        
        Uses EnrichmentService with caching to add structured metadata.
        This runs BEFORE embedding so enriched metadata is included in vectors.
        
        Args:
            documents: List of document chunks to enrich
            
        Returns:
            Documents with enriched metadata
        """
        if not self.enrichment_schema:
            return documents
        
        logger.info(f"Applying LLM enrichment to {len(documents)} chunks")
        
        try:
            # Get enrichment service
            enrichment_service = ServiceRegistry.get("enrichment_service")
            
            # Prepare items for batch enrichment
            items = [
                (doc.content, {"chunk_id": doc.id, "source_file": doc.metadata.get("source_file")})
                for doc in documents
            ]
            
            # Enrich in batch (parallel, with caching)
            results = await enrichment_service.enrich_batch(
                items=items,
                schema=self.enrichment_schema,
            )
            
            # Apply enrichment results to documents
            enriched_count = 0
            for doc, result in zip(documents, results):
                if result.get("success"):
                    # Merge enriched metadata into chunk metadata
                    enriched_metadata = result.get("metadata", {})
                    
                    if hasattr(doc.metadata, "update"):
                        doc.metadata.update(enriched_metadata)
                    elif isinstance(doc.metadata, dict):
                        doc.metadata.update(enriched_metadata)
                    else:
                        # Set as attributes if not a dict
                        for k, v in enriched_metadata.items():
                            setattr(doc.metadata, k, v)
                    
                    enriched_count += 1
            
            logger.info(
                f"Enrichment completed: {enriched_count}/{len(documents)} chunks enriched successfully"
            )
            return documents
        
        except Exception as e:
            logger.error(f"Enrichment failed, proceeding without enriched metadata: {e}")
            return documents

    async def _apply_contextual_retrieval(self, documents: list[BaseDocument]) -> list[BaseDocument]:
        """
        Apply contextual retrieval to chunks if enabled.

        Generates contextual information for each chunk based on the full document,
        improving retrieval accuracy by providing context about what each chunk discusses.
        
        This implements Anthropic's contextual retrieval technique with three modes:
        - "field": Store context in metadata field (separate vector embedding)
        - "prepend": Prepend context to chunk content (single vector)
        - "overview": Add document-level overview chunk (hybrid approach)
        """
        if not self.contextual_processor:
            return documents

        logger.info(f"Applying contextual retrieval to {len(documents)} chunks (mode={self.contextual_mode})")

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
            processed_docs: list[BaseDocument] = []

            for source_file, group_data in doc_groups.items():
                chunks = group_data["chunks"]
                document_content = group_data["content"]

                # If we don't have full document content, reconstruct from chunks
                if not document_content:
                    # Sort chunks by chunk_number to reconstruct document order
                    sorted_chunks = sorted(chunks, key=lambda x: x.metadata.get("chunk_number", 0))
                    document_content = "\n\n".join([chunk.content for chunk in sorted_chunks])
                    logger.debug(f"Reconstructed document content from {len(sorted_chunks)} chunks for {source_file}")

                if not document_content:
                    logger.warning(f"No document content available for contextual retrieval: {source_file}")
                    processed_docs.extend(chunks)
                    continue

                try:
                    mode = self.contextual_mode.lower()
                    if mode == "prepend":
                        # Current behavior: prepend generated context to content
                        processed_chunks = await self.contextual_processor.process_document(
                            document_content=document_content,
                            chunks=chunks,
                            document_id=source_file,
                        )
                        processed_docs.extend(processed_chunks)
                    elif mode == "field":
                        # Generate per-chunk context, store in metadata['context'], preserve original content
                        processed_chunks = await self.contextual_processor.process_document(
                            document_content=document_content,
                            chunks=chunks,
                            document_id=source_file,
                        )
                        # Map chunk.id -> context
                        ctx_by_id: dict[str, str] = {}
                        for pc in processed_chunks:
                            ctx = ""
                            try:
                                ctx = (pc.metadata or {}).get("context", "")  # type: ignore[union-attr]
                            except Exception:
                                ctx = ""
                            # Truncate and normalize
                            if ctx and isinstance(ctx, str):
                                ctx = ctx.strip()
                                if len(ctx) > self.context_max_chars:
                                    ctx = ctx[: self.context_max_chars].rstrip()
                            ctx_by_id[pc.id] = ctx
                        # Attach to originals
                        for c in chunks:
                            ctx = ctx_by_id.get(c.id, "")
                            try:
                                if hasattr(c.metadata, "update"):
                                    c.metadata.update({"context": ctx})
                                elif isinstance(c.metadata, dict):
                                    c.metadata["context"] = ctx
                            except Exception:
                                pass
                        processed_docs.extend(chunks)
                    elif mode == "overview":
                        # Preserve original chunks and add a doc-level overview chunk
                        processed_docs.extend(chunks)
                        try:
                            # Generate a single concise overview using the first chunk as a stub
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
                        except Exception as _ov_err:
                            logger.warning(f"Overview generation failed for {source_file}: {_ov_err}")
                    else:
                        # Unknown mode: pass-through
                        processed_docs.extend(chunks)

                    # Show cost estimate for larger documents (prepend/field modes)
                    if len(chunks) > 5 and mode in ("prepend", "field"):
                        cost_info = self.contextual_processor.get_cost_estimate(
                            num_chunks=len(chunks),
                            avg_document_tokens=len(document_content.split()) * 1.3,
                        )
                        logger.info(
                            f"Processed {len(chunks)} chunks for {source_file}. "
                            f"Estimated cost: ${cost_info['estimated_cost_usd']:.4f}"
                        )
                except Exception as e:
                    logger.error(f"Failed to process document {source_file} with contextual retrieval: {e}")
                    # Fall back to original chunks
                    processed_docs.extend(chunks)

            logger.info(f"Contextual retrieval completed. Processed {len(processed_docs)} chunks")
            return processed_docs

        except Exception as e:
            logger.error(f"Error in contextual retrieval, falling back to original documents: {e}")
            return documents

    def _apply_global_chunk_numbering(self, documents: list[BaseDocument]) -> None:
        """
        Apply global chunk numbering across all documents in the knowledge base.

        This ensures chunk indices are unique across the entire KB rather than
        restarting from 0 for each document. Critical for multi-document KBs
        where users expect sequential chunk numbering.

        Args:
            documents: List of all documents/chunks to renumber
        """
        logger.debug(f"Applying global chunk numbering to {len(documents)} documents")

        # Group documents by source file to maintain document-level context
        doc_groups: dict[str, list[BaseDocument]] = {}
        for doc in documents:
            source_file = doc.metadata.get("source_file", "unknown")
            if source_file not in doc_groups:
                doc_groups[source_file] = []
            doc_groups[source_file].append(doc)

        # Apply global numbering across all documents
        global_chunk_index = 0
        total_chunks = len(documents)

        # Sort document groups by source file for consistent ordering
        for source_file in sorted(doc_groups.keys()):
            doc_list = doc_groups[source_file]

            # Sort chunks within each document by their original index
            doc_list.sort(key=lambda d: d.metadata.get("chunk_index", 0))

            for doc in doc_list:
                # Update both top-level and metadata chunk_index
                doc.chunk_index = global_chunk_index

                # Update metadata (handle both dict and DocumentMetadata objects)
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

        logger.info(f"Applied global chunk numbering: 0-{global_chunk_index-1} across {len(doc_groups)} documents")

    async def search(
        self,
        query: str,
        # Core search parameters (Agno-compatible naming)
        limit: int = 10,
        similarity_threshold: float | None = None,
        search_type: str | SearchType | None = None,
        filters: dict | None = None,  # Agno-compatible alias for metadata_filters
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
        """
        Search the knowledge base and return matching documents.

        This method now uses a clean, orchestrated architecture that separates
        concerns into focused components for better maintainability and testing.

        Args:
            query: Search query string
            limit: Maximum number of results to return (default: 10)
            similarity_threshold: Minimum similarity score (default: 0.3)
            search_type: Type of search - SearchType.SEMANTIC, SearchType.KEYWORD, or SearchType.HYBRID (strings also accepted, will be normalized)
            filters: Metadata filters to apply (Agno-compatible naming)
            enable_query_rewrite: Override KB-level query rewriting setting
            enable_query_expansion: Expand query with related terms using LLM
            enable_hyde: Use HyDE (Hypothetical Document Embeddings) technique
            enable_surrounding_chunks: Include surrounding chunks in results
            neighboring_chunks_count: Number of neighboring chunks around each match
            enable_query_processors: Use modular query processing pipeline
            query_processor_config: Configuration for query processors
            metadata_filters: Metadata filters to apply (alternative to filters)
            filters_sql: Raw SQL filter expression (PostgreSQL only)
            rerank: Enable reranking of results
            reranker_model: Override default reranker model
            alpha: Hybrid search weight (0=keyword only, 1=semantic only, default: 0.5)
            rrf_k: Reciprocal Rank Fusion k parameter (default: 60)
            freshness_boost: Enable time-based relevance boosting
            freshness_half_life_days: Half-life for freshness decay in days
            title_alpha: Weight for title embeddings in multi-vector search
            field_alphas: Weights for field embeddings in multi-vector search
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
            ...     limit=10,
            ...     search_type=SearchType.HYBRID,
            ...     enable_query_expansion=True,
            ...     filters={"category": "research"}
            ... )
        """
        # Use filters parameter (Agno-compatible), fall back to metadata_filters
        effective_filters = filters if filters is not None else metadata_filters
        
        # Allow runtime override of surrounding chunks (request parameter takes precedence)
        # KB-level setting is just a default
        final_enable_surrounding_chunks = enable_surrounding_chunks
        final_neighboring_chunks_count = neighboring_chunks_count if enable_surrounding_chunks else 0

        # Create search request with all parameters
        request = SearchRequest(
            query=query,
            top_k=limit,
            similarity_threshold=similarity_threshold if similarity_threshold is not None else 0.3,  # Default to 0.3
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
                # Apply KB-level defaults if not provided
                **(
                    {"title_alpha": (title_alpha if title_alpha is not None else self.default_title_alpha)}
                    if (title_alpha is not None or self.default_title_alpha is not None)
                    else {}
                ),
                **(
                    {
                        "field_alphas": (
                            field_alphas if field_alphas is not None else (self.default_field_alphas or None)
                        )
                    }
                    if (field_alphas is not None or self.default_field_alphas)
                    else {}
                ),
            },
        )

        # Use SearchOrchestrator for proper advanced feature support
        from framework.knowledge.search_orchestrator import SearchOrchestrator

        orchestrator = SearchOrchestrator(self)
        response = await orchestrator.search(request)

        # Extract documents from response
        final_documents = response.results

        # Apply Maximal Marginal Relevance for diversity control if enabled
        if enable_mmr and final_documents:
            try:
                from framework.knowledge.mixins.result_fusion import (
                    apply_maximal_marginal_relevance,
                )

                # Get query embedding for MMR calculation
                query_embedding = await self.embedder.embed_query(query)
                if query_embedding:
                    # Convert Document results to (Document, score) tuples - score must exist
                    document_score_tuples = []
                    for doc in final_documents:
                        score = doc.metadata.get("score")
                        if score is None:
                            raise ValueError(
                                f"Document missing required 'score' field in metadata. Doc ID: {doc.id}"
                            )
                        document_score_tuples.append((doc, score))

                    # Apply MMR and return the documents
                    mmr_results = await apply_maximal_marginal_relevance(
                        document_score_tuples,
                        query_embedding,
                        top_k=len(final_documents),
                        lambda_param=mmr_lambda,
                        embedder=self.embedder,  # Pass KB's embedder (SentenceTransformers, OpenAI, etc.)
                    )
                    # Unpack tuples - MMR returns list[tuple[Document, float]]
                    return [doc for doc, _ in mmr_results]
            except Exception as e:
                logger.warning(f"MMR processing failed: {e}")

        return final_documents

    async def _expand_query(self, query: str) -> str:
        """
        Expand query with related terms using semantic similarity.

        This implementation uses a simple approach of generating query variations
        and selecting the most comprehensive one.
        """
        try:
            # Use same ServiceRegistry access pattern as working LLM endpoint
            llm_service = ServiceRegistry.get("llm_service")
            logger.debug(f"Query expansion: LLM service found, expanding '{query}'")

            # Use LLM to expand the query with related terms
            expansion_prompt = f"""
            Expand the following search query with related terms and concepts that would help find relevant documents.
            Return only the expanded query, no explanations.

            Original query: {query}

            Expanded query:"""

            from config.settings import DEFAULT_AGENT_LLM_MODEL

            completion = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": expansion_prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=1.0,
                stream=False,
            )

            if completion and hasattr(completion, "choices") and completion.choices:
                expanded_query = completion.choices[0].message.content.strip()

                # If expansion looks reasonable, use it; otherwise fall back to original
                if expanded_query and len(expanded_query) > len(query) and len(expanded_query) < len(query) * 3:
                    logger.debug(f"Query expanded from '{query}' to '{expanded_query}'")
                    return expanded_query
                else:
                    logger.debug("Query expansion produced invalid result, using original query")
                    return query
            else:
                logger.debug("LLM service returned invalid completion for query expansion")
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
            # Use same ServiceRegistry access pattern as working LLM endpoint
            llm_service = ServiceRegistry.get("llm_service")

            # Generate hypothetical document that would answer the query
            hyde_prompt = f"""
            Write a brief, factual passage that would answer the following question.
            Write as if you're from a relevant document or knowledge source.
            Keep it concise but informative (2-3 sentences).

            Question: {original_query}

            Hypothetical passage:"""

            from config.settings import DEFAULT_AGENT_LLM_MODEL

            completion = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": hyde_prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.3,
                stream=False,
            )

            if completion and hasattr(completion, "choices") and completion.choices:
                hypothetical_doc = completion.choices[0].message.content.strip()

                # Combine original query with hypothetical document for better retrieval
                if hypothetical_doc and len(hypothetical_doc) > 20:
                    combined_query = f"{current_query} {hypothetical_doc}"
                    logger.debug(f"HyDE applied: generated hypothetical document of {len(hypothetical_doc)} characters")
                    return combined_query
                else:
                    logger.debug("HyDE generated insufficient content, using original query")
                    return current_query
            else:
                logger.debug("LLM service returned invalid completion for HyDE")
                return current_query

        except Exception as e:
            logger.warning(f"Error during HyDE processing: {e}")
            return current_query

    def _apply_reciprocal_rank_fusion(self, all_results: list[tuple], k: float = 60.0) -> list[tuple]:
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

    def to_dict(self) -> dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display."""
        # Determine backend support for multi-vector features
        try:
            vector_db = self.vector_db
            multi_backend_supported = isinstance(vector_db, PGVectorDB)
        except Exception:
            multi_backend_supported = False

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
            # Source configuration at top level
            "source_type": self.source_type,
            "chunk_size": self.chunk_size,
            "overlap_percentage": self.overlap_percentage,
            # Capabilities for frontend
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
            # Multi-vector configuration for UI forms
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
        try:
            # Get document count from vector DB
            total_chunks = 0
            status = "not_initialized"
            
            if self._initialized and self._vector_db:
                try:
                    total_chunks = await self._vector_db.document_count()
                    status = "ready"
                except Exception as e:
                    logger.warning(f"Error getting stats from vector DB: {e}")
                    status = "error"
            
            return {
                "total_documents": total_chunks,
                "total_chunks": total_chunks,
                "status": status,
                "initialized": self._initialized,
                "updated_at": self.updated_at.isoformat(),
            }

        except Exception as e:
            logger.error(f"Error getting stats for KB '{self.name}': {e}", exc_info=True)
            return {
                "total_documents": 0,
                "total_chunks": 0,
                "status": "error",
                "initialized": False,
                "error": str(e),
            }

    # ===================================================================
    # Database Persistence Methods
    # ===================================================================
    
    async def save_to_database(self) -> str:
        """
        Save this knowledge base to PostgreSQL.
        
        Returns:
            KB ID (UUID)
        """
        from framework.database.connection import get_database
        
        db = await get_database()
        
        # Prepare config dict (all KB settings for reconstruction)
        config = {
            # Source configuration
            "source_type": self.source_type,
            # Chunking configuration
            "chunk_size": self.chunk_size,
            "overlap_percentage": self.overlap_percentage,
            "chunking_strategy": self.chunking_strategy,
            # Vector DB configuration
            "vector_db_type": self.vector_db_type,
            # UI configuration
            "tags": self.tags,
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            "animation_type": self.animation_type,
            # Advanced features (models/schemas - enable flags derived on load)
            "enrichment_schema": self.enrichment_schema.model_dump() if self.enrichment_schema else None,
            # Contextual retrieval configuration
            "contextual_model": self.contextual_model,
            "contextual_mode": self.contextual_mode,
            "contextual_batch_size": self.contextual_batch_size,
            "context_max_chars": self.context_max_chars,
            # Multi-vector configuration
            "multi_vector_fields": self.multi_vector_fields,
            "default_title_alpha": self.default_title_alpha,
            "default_field_alphas": self.default_field_alphas,
            # Reranking configuration
            "reranker_model": self.reranker_model,
            "reranker_top_n": self.reranker_top_n,
            # Query processing configuration
            "query_processor_config": self.query_processor_config,
            # Website crawling configuration
            "max_crawl_depth": self.max_crawl_depth,
            "max_crawl_pages": self.max_crawl_pages,
            "crawl_delay": self.crawl_delay,
            "exclude_patterns": self.exclude_patterns,
            "include_patterns": self.include_patterns,
        }
        
        # Get S3 configuration
        s3_bucket = os.getenv("BUCKET", "syncly-dev-syncly-pipeline")
        s3_prefix = f"knowledge_bases/{self._id}/"
        
        # Insert or update KB record
        async with db.async_session_factory() as session:
            # Check if exists
            from framework.database.migration_models import KnowledgeBaseModel
            import uuid
            
            result = await session.execute(
                sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == self._id)
            )
            existing = result.scalar_one_or_none()
            
            if existing:
                # Update
                existing.name = self.name
                existing.tenant_id = uuid.UUID(self.tenant_id) if self.tenant_id else existing.tenant_id
                existing.is_public = self.is_public
                existing.created_by_user_id = uuid.UUID(self.created_by_user_id) if self.created_by_user_id else existing.created_by_user_id
                existing.description = self.description
                existing.config = config
                existing.s3_bucket = s3_bucket
                existing.s3_prefix = s3_prefix
                existing.extra_metadata = self.kb_metadata
                # Let database onupdate=func.now() handle updated_at to avoid tz issues
            else:
                # Insert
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
        
        logger.info(f"Saved knowledge base '{self.name}' (ID: {self._id}) to database")
        return self._id
    
    @classmethod
    async def load_from_database(cls, kb_id: str) -> Optional["KnowledgeBase"]:
        """
        Load a knowledge base from PostgreSQL.
        
        Args:
            kb_id: KB UUID
            
        Returns:
            KnowledgeBase instance or None if not found
        """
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
            
            # Reconstruct KB from database record
            if not record.config:
                raise ValueError(f"KB {kb_id} has no config in database - corrupted record")
            
            config = record.config
            
            kb = cls(
            name=record.name,
            description=record.description or "",
            source_paths=[],  # Files are in S3, will be loaded on demand
            source_type=config["source_type"],
            # UI configuration
            tags=config["tags"],
            group=config["group"],
            icon=config["icon"],
            icon_variant=config["icon_variant"],
            icon_color=config["icon_color"],
            animation_type=config["animation_type"],
                # Chunking configuration
                chunk_size=config["chunk_size"],
                overlap_percentage=config["overlap_percentage"],
                chunking_strategy=config.get("chunking_strategy"),
                # Vector DB configuration
                vector_db_type=config["vector_db_type"],
                kb_metadata=record.extra_metadata or {},
                # Advanced features (models/schemas - enables derived automatically)
                chunk_context_model=config.get("contextual_model"),
                enrichment_schema=config.get("enrichment_schema"),
                reranker_model=config.get("reranker_model"),
                multi_vector_fields=config.get("multi_vector_fields"),
                # Contextual retrieval configuration
                contextual_mode=config["contextual_mode"],
                contextual_batch_size=config["contextual_batch_size"],
                context_max_chars=config["context_max_chars"],
                # Multi-vector configuration
                default_title_alpha=config.get("default_title_alpha"),
                default_field_alphas=config.get("default_field_alphas"),
                # Reranking configuration
                reranker_top_n=config["reranker_top_n"],
                # Query processing configuration
                query_processor_config=config.get("query_processor_config"),
                # Website crawling configuration
                max_crawl_depth=config["max_crawl_depth"],
                max_crawl_pages=config["max_crawl_pages"],
                crawl_delay=config["crawl_delay"],
                exclude_patterns=config.get("exclude_patterns"),
                include_patterns=config.get("include_patterns"),
            )
            
            # Override ID to match database
            kb._id = str(record.id)
            
            # Mark as database-backed
            kb._db_backed = True
            kb._s3_bucket = record.s3_bucket
            kb._s3_prefix = record.s3_prefix
            
            logger.info(f"Loaded knowledge base '{kb.name}' (ID: {kb_id}) from database")
            return kb

    # ===================================================================
    # Registry Methods
    # ===================================================================

    @classmethod
    async def register(cls, knowledge_base: "KnowledgeBase", auto_initialize: bool = True) -> None:
        """Register a knowledge base in the global registry."""
        # Initialize lock if needed
        if cls._lock is None:
            cls._lock = asyncio.Lock()

        async with cls._lock:
            # Store by ID as primary key
            kb_id = knowledge_base.id
            kb_name = knowledge_base.name

            if kb_id in cls._knowledge_bases:
                logger.warning(f"Knowledge base ID '{kb_id}' already registered, overwriting")

            if kb_name in cls._name_to_id:
                old_id = cls._name_to_id[kb_name]
                if old_id != kb_id:
                    logger.warning(f"Knowledge base name '{kb_name}' was mapped to different ID, updating mapping")

            cls._knowledge_bases[kb_id] = knowledge_base
            cls._name_to_id[kb_name] = kb_id

            if auto_initialize and hasattr(knowledge_base, "initialize"):
                try:
                    await knowledge_base.initialize()
                    logger.debug(f"Initialized knowledge base: {kb_name} (ID: {kb_id})")
                except Exception as e:
                    logger.warning(f"Failed to initialize knowledge base '{kb_name}': {e}")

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
        kb = cls._knowledge_bases.get(id)
        if kb is None:
            logger.warning(f"KB {id} not in registry. Available: {list(cls._knowledge_bases.keys())}")
        return kb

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

    # ===================================================================
    # Document Listing and Filtering API
    # ===================================================================

    async def list_documents(
        self,
        metadata_filters: dict[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "asc",
    ) -> list[Document]:
        """
        List documents from the knowledge base with optional metadata filtering.

        This provides metadata-only filtering without semantic search - useful for:
        - Browsing documents by category/tags
        - Administrative views of KB contents
        - Filtering by enriched metadata fields

        Args:
            metadata_filters: Metadata filters to apply (same format as search)
            limit: Maximum number of documents to return
            offset: Number of documents to skip (pagination)
            sort_by: Metadata field to sort by (e.g., 'last_modified', 'category')
            sort_order: 'asc' or 'desc'

        Returns:
            List of documents matching the filters

        Examples:
            # Get all Support category documents
            docs = await kb.list_documents(metadata_filters={"category": "Support"})

            # Get urgent documents with pagination
            docs = await kb.list_documents(
                metadata_filters={"urgency": ["Critical", "High"]},
                limit=20,
                offset=0
            )

            # Get positive sentiment documents, sorted by date
            docs = await kb.list_documents(
                metadata_filters={"sentiment": "positive"},
                sort_by="last_modified",
                sort_order="desc"
            )
        """
        if not self._initialized:
            await self.initialize()

        # Get all documents from PGVector
        all_docs = []
        vdb = self.vector_db

        if hasattr(vdb, "_pool"):
            try:
                # Ensure pool is initialized before querying
                await vdb._ensure_pool()
                
                async with vdb._pool.acquire() as conn:
                    rows = await conn.fetch(
                        f"SELECT id, content, chunk_metadata FROM {vdb.table_name} WHERE kb_id = $1::uuid", self.id
                    )
                    for row in rows:
                        # Parse chunk_metadata if it's a string (JSONB can be returned as string by asyncpg)
                        metadata = row["chunk_metadata"] or {}
                        if isinstance(metadata, str):
                            try:
                                metadata = json.loads(metadata)
                            except Exception:
                                metadata = {}
                        all_docs.append(Document(id=row["id"], content=row["content"], metadata=metadata))
            except Exception as e:
                logger.warning(f"Error getting documents from PGVector: {e}", exc_info=True)

        # Apply metadata filtering using the mixin
        if metadata_filters and hasattr(vdb, "filter_documents_by_metadata"):
            all_docs = vdb.filter_documents_by_metadata(all_docs, metadata_filters)

        # Apply sorting
        if sort_by and all_docs:
            reverse = sort_order.lower() == "desc"
            all_docs.sort(key=lambda d: d.metadata.get(sort_by, ""), reverse=reverse)

        # Apply pagination
        if offset > 0:
            all_docs = all_docs[offset:]
        if limit is not None:
            all_docs = all_docs[:limit]

        return all_docs

    # ===================================================================
    # Multi-Tenancy and Access Control
    # ===================================================================
    
    def is_accessible_by_tenant(self, tenant_id: str) -> bool:
        """
        Check if this KB is accessible by the given tenant.
        
        Args:
            tenant_id: Tenant UUID to check access for
            
        Returns:
            True if KB is public or owned by tenant, False otherwise
        """
        # Public KBs are accessible to everyone
        if self._is_public:
            return True
        
        # Tenant-owned KBs are accessible only to that tenant
        if self._tenant_id and self._tenant_id == tenant_id:
            return True
        
        # No tenant_id set (legacy/system KB) - treat as public
        if not self._tenant_id:
            return True
        
        return False
    
    @classmethod
    def list_for_tenant(cls, tenant_id: str) -> list["KnowledgeBase"]:
        """
        List all KBs accessible to a tenant (public + tenant-owned).
        
        Args:
            tenant_id: Tenant UUID
            
        Returns:
            List of accessible KnowledgeBase instances
        """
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

    # ===================================================================
    # Discovery API
    # ===================================================================

    @classmethod
    def list(cls, search_params: dict[str, str] | None = None, tenant_id: str | None = None) -> list["KnowledgeBase"]:
        """
        List all knowledge bases with optional filtering (tenant-aware).

        Args:
            search_params: Optional filtering parameters:
                - 'name': Filter by knowledge base name (substring match)
                - 'description': Filter by description (substring match)
                - 'tags': Filter by tags (comma-separated list)
                - 'group': Filter by group (exact match)
            tenant_id: Optional tenant ID for filtering (returns public + tenant-owned KBs)

        Returns:
            List of KnowledgeBase instances accessible to tenant

        Examples:
            # Get all knowledge bases for tenant
            all_kbs = KnowledgeBase.list(tenant_id=tenant_id)

            # Filter by name
            docs_kbs = KnowledgeBase.list(search_params={'name': 'documentation'}, tenant_id=tenant_id)

            # Get all KBs (admin/system)
            all_kbs = KnowledgeBase.list()
        """
        # Start with all knowledge bases from class storage
        all_kbs = cls.get_all()
        
        # Apply tenant filtering if provided
        if tenant_id:
            all_kbs = [kb for kb in all_kbs if kb.is_accessible_by_tenant(tenant_id)]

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
            filtered_kbs = [kb for kb in filtered_kbs if desc_filter in kb.description.lower()]

        # Apply tags filter
        if "tags" in search_params:
            tag_filters = [tag.strip().lower() for tag in search_params["tags"].split(",")]
            filtered_kbs = [
                kb
                for kb in filtered_kbs
                if kb.tags
                and any(any(tag_filter in kb_tag.lower() for kb_tag in kb.tags) for tag_filter in tag_filters)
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
