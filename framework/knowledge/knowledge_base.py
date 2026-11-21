# pyright: reportCallIssue=false, reportOptionalMemberAccess=false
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

    params = SearchParams(top_k=10, search_type="hybrid")
    results = await kb.search("query", params=params)
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import inspect
import os
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.context.tool_context import get_auth_principal, get_tenant_id
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
    runtime_managed_file_is_enabled,
)
from framework.extensions.eval_environments import EvalEnvironmentKnowledgeSource

# Import knowledge base components
from framework.knowledge.base import (
    BaseEmbedder,
    BaseKnowledgeSource,
    Document as BaseDocument,
    SourceDocumentUnavailableError,
)
from framework.knowledge.chunking import DocumentSplitter, parse_chunking_strategy, resolve_chunking_config

# Import constants
from framework.knowledge.constants import (
    DEFAULT_CONTEXT_MAX_CHARS,
    DEFAULT_EMBEDDING_DIMENSION,
)
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.enrichment import EnrichmentSchema
from framework.knowledge.exceptions import IndexingError, SearchError, SearchTimeoutError
from framework.knowledge.kb_config import REMOVED_SOURCE_TYPES, KBConfig, RemovedKnowledgeSourceTypeError

# Import VDB types
from framework.knowledge.kb_persistence import (
    build_kb_cache_fingerprint,
    build_kb_config_dict,
    mark_enrichment_completed,
    source_kb_metadata,
)
from framework.knowledge.kb_source_objects import validate_kb_source_object_key
from framework.knowledge.metadata_filters import metadata_field_sql
from framework.knowledge.mixins.result_fusion import apply_maximal_marginal_relevance
from framework.knowledge.processing_status import get_processing_status, with_processing_status
from framework.knowledge.processors import ContextualConfig, ContxtProcessor
from framework.knowledge.query_rewriters import LLMQueryRewriter
import framework.knowledge.rerankers.litellm_reranker as litellm_reranker
from framework.knowledge.scope_policy import owner_scope_from_columns, validate_knowledge_base_owner_in_session
from framework.knowledge.search_config import get_performance_constant
from framework.knowledge.search_models import SearchParams, SearchType
from framework.knowledge.search_orchestrator import SearchOrchestrator
from framework.knowledge.source_files import (
    SourceFileRecord,
    SourceGenerationConflict,
    SourceProcessingFailure,
    SourceVersion,
    fail_source_processing,
    verify_local_source_file,
)
from framework.knowledge.source_text import persist_source_text
from framework.knowledge.sources.file import FileKnowledgeSource

# Import all source types
from framework.knowledge.sources.website import WebsiteKnowledgeSource
from framework.knowledge.vectordb.pgvector_db import MISSING_CACHE_FINGERPRINT, DocumentChunkBatch, PGVectorDB
from framework.llm.retry_manager import RetryManager
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import RetryStrategy
from framework.observability.llmobs import (
    annotate_llmobs_span,
    mark_llmobs_span_error,
    resolve_ml_app,
    start_llmobs_span,
)
from framework.observability.metrics import MetricsClient
from framework.observability.tracing import start_span
from framework.plugins.contracts import ScopeRef
from framework.security.redaction import redact_value
from framework.services import ServiceRegistry

if TYPE_CHECKING:
    from framework.batch.job_store import BatchJobOwnership
    from framework.knowledge.creation_ownership import CreationWorkerOwnership
from framework.services.s3_service import get_s3_service, get_tenant_s3_bucket_name

# KBPersistence and KBIngestion removed - all methods are on KnowledgeBase directly

logger = get_logger()

_shared_embedders: dict[tuple[str, str, int | None, bool], LiteLLMEmbedder] = {}

# Use the Document class from the base module
Document = BaseDocument


def _source_path_is_represented(path: str, indexed_source_files: set[str]) -> bool:
    """True when a configured source path has at least one indexed document.

    Zip archives index members under ``{zip}!/{member}`` (see
    ``FileKnowledgeSource._extract_zip_files``), so a member match also
    represents the archive path itself.
    """
    if path.lower().endswith(".zip"):
        member_prefix = f"{path}!/"
        return any(source_file == path or source_file.startswith(member_prefix) for source_file in indexed_source_files)
    return path in indexed_source_files


def _document_id_for_source_identity(source_identity: str) -> str:
    if not isinstance(source_identity, str) or not source_identity:
        raise ValueError("source_identity must be a non-empty string")
    return hashlib.sha256(source_identity.encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class _ChunkVectors:
    """Contextualized chunks with their content, title, and per-field embeddings, index-aligned."""

    chunks: list[BaseDocument]
    embeddings: list[list[float]]
    title_embeddings: list[list[float] | None] | None
    field_embeddings: dict[str, list[list[float] | None]]


class KnowledgeBase:
    """Universal knowledge base — document storage + retrieval + search.

    Construct with keyword arguments matching ``KBConfig`` fields. The config
    object is built internally; callers don't construct it themselves.
    """

    def __init__(
        self,
        name: str,
        description: str,
        source_paths: list[str] | None = None,
        source_type: str = "file",
        # Ownership / Tenant
        is_public: bool = False,
        created_by_user_id: str | None = None,
        tenant: str | None = None,
        owner_scope: ScopeRef | None = None,
        # Basic configuration
        tags: list[str] | None = None,
        group: str = "Knowledge Bases",
        icon: str = "database",
        icon_variant: str = "outline",
        icon_color: str = "blue",
        animation_type: str = "none",
        # Chunking configuration. ``chunk_size=None`` means "auto": each file's
        # per-document-type YAML default size applies; an int overrides uniformly.
        chunk_size: int | None = None,
        overlap_percentage: float = 0.15,
        chunking_strategy: str | None = None,
        embedding_model: str | None = None,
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
        query_processor_config: dict[str, Any] | None = None,
        # Source-specific config (e.g. {"website": {max_depth, max_pages, ...}}).
        # Only populate the entry matching ``source_type``.
        source_config: dict[str, Any] | None = None,
    ):
        """Initialize the knowledge base.

        See KBConfig for parameter documentation. ``KBConfig`` is built
        internally from the kwargs you pass; you don't construct it yourself.
        """
        # KBConfig list/dict fields use ``field(default_factory=...)``; only
        # forward optional collection kwargs when caller supplied a value so
        # ``None`` doesn't override the dataclass default.
        optional_collections: dict[str, Any] = {}
        if source_paths is not None:
            optional_collections["source_paths"] = source_paths
        if tags is not None:
            optional_collections["tags"] = tags
        if kb_metadata is not None:
            optional_collections["kb_metadata"] = kb_metadata
        if multi_vector_fields is not None:
            optional_collections["multi_vector_fields"] = multi_vector_fields
        if query_processor_config is not None:
            optional_collections["query_processor_config"] = query_processor_config
        if source_config is not None:
            optional_collections["source_config"] = source_config

        cfg = KBConfig(
            name=name,
            description=description,
            source_type=source_type,
            is_public=is_public,
            created_by_user_id=created_by_user_id,
            tenant=tenant,
            group=group,
            icon=icon,
            icon_variant=icon_variant,
            icon_color=icon_color,
            animation_type=animation_type,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunking_strategy=chunking_strategy,
            embedding_model=embedding_model,
            vector_db_type=vector_db_type,
            collection_name=collection_name,
            chunk_context_model=chunk_context_model,
            enrichment_schema=enrichment_schema,
            reranker_model=reranker_model,
            contextual_mode=contextual_mode,
            contextual_batch_size=contextual_batch_size,
            context_max_chars=context_max_chars,
            default_title_alpha=default_title_alpha,
            default_field_alphas=default_field_alphas,
            reranker_top_n=reranker_top_n,
            **optional_collections,
        )

        self._config = cfg
        self._init_from_config(cfg)
        self.owner_scope = owner_scope

    def _init_from_config(self, cfg: KBConfig) -> None:
        """Initialize KB properties from a KBConfig object."""

        # Basic properties
        self._id = str(uuid.uuid4())
        self._eval_source: EvalEnvironmentKnowledgeSource | None = None
        self._eval_namespace: str | None = None
        self.name = cfg.name
        self.description = cfg.description
        self.available = True
        self.source_index_empty = False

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
        self.embedding_model = cfg.embedding_model

        # Vector database configuration
        self.vector_db_type = cfg.vector_db_type
        self.collection_name = cfg.collection_name or cfg.name
        self.kb_metadata = dict(cfg.kb_metadata) if cfg.kb_metadata else {}

        # Enrichment configuration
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

        # If contextual mode is "field", ensure context is in multi-vector fields.
        # Do this BEFORE filtering alphas so a user-supplied `context` alpha survives.
        if self.contextual_model and self.contextual_mode == "field" and "context" not in self.multi_vector_fields:
            self.multi_vector_fields.append("context")

        if self.default_field_alphas:
            self.default_field_alphas = {
                field: float(alpha)
                for field, alpha in self.default_field_alphas.items()
                if field in self.multi_vector_fields and isinstance(alpha, int | float)
            }

        # Reranking configuration
        self.reranker_model = cfg.reranker_model
        self.reranker_top_n = cfg.reranker_top_n

        # Query processing configuration — per-processor config overrides
        # for MultiQueryProcessor / HyDEProcessor. Keys: "multi_query", "hyde".
        self.query_processor_config = dict(cfg.query_processor_config) if cfg.query_processor_config else {}

        # Source-specific config (e.g. website crawling knobs under ["website"]).
        self.source_config = dict(cfg.source_config) if cfg.source_config else {}

        # Runtime state
        self._source = None
        self._embedder = None
        self._embedding_model_mismatch: str | None = None
        self._prepared_embedding_model: str | None = None
        self._indexed_embedding_model: str | None = None
        self._vector_db = None
        self._reranker = None
        self._query_rewriter = None
        self._contextual_processor = None
        self._search_orchestrator = None
        self._initialized = False
        # Tracks whether ``build_or_load`` (the source-loading path) has
        # actually run. The connection-only init (``load_source=False``)
        # leaves this False so a subsequent ``initialize(load_source=True)``
        # still runs the loader instead of short-circuiting on
        # ``_initialized``.
        self._source_loaded = False
        self._force_rebuild_after_failure = False
        # Configured paths the last completed build produced no chunks for
        # (empty extraction, vanished staging file). Excluded from the cache
        # completeness expectation so one such path cannot force a rebuild on
        # every subsequent ``build_or_load``.
        self._chunkless_source_paths: set[str] = set()
        self._last_rebuild_deleted_chunks = 0
        self._last_build_chunk_count: int | None = None
        self._init_lock = asyncio.Lock()

        # Database-backed KB tracking
        self._db_backed = False
        self._s3_bucket = None
        self._s3_prefix = None

        self.created_at = datetime.now(timezone.utc)
        self.updated_at = datetime.now(timezone.utc)
        self.enrichment_completed_at: datetime | None = None

    def _resolved_chunking_strategy(self) -> Any:
        """Return the configured chunking strategy, falling back for stale persisted values."""
        if not self.chunking_strategy:
            return None

        try:
            return parse_chunking_strategy(self.chunking_strategy)
        except ValueError as e:
            logger.warning(f"Invalid chunking strategy for KB '{self.name}': {e}; using each document type's default")
            return None

    def _enrichment_source_kwargs(self) -> dict[str, Any]:
        """Common ``enrichment_schema`` + ``kb_metadata`` kwargs for source loaders.

        File-format sources that accept enrichment (file, url, website) all
        forward the same two attributes from the KB. Centralizing avoids the
        risk of one site silently dropping a field when the source signature
        evolves.
        """
        return {
            "enrichment_schema": self.enrichment_schema,
            "kb_metadata": source_kb_metadata(self.kb_metadata),
        }

    def _storage_tenant(self) -> str:
        """Resolve the tenant required for persisted KB source objects."""
        tenant = self._tenant or get_tenant_id()
        if not tenant:
            raise RuntimeError(f"KnowledgeBase '{self.id}' requires a tenant for S3 source storage")
        return tenant

    async def _upload_local_source_object(self, file_path: Path) -> str | None:
        """Upload a persisted local source and return the authoritative S3 key."""
        if not self._db_backed:
            return None

        s3_key = await get_s3_service(self._storage_tenant()).upload_kb_file(
            kb_id=self.id,
            local_file_path=str(file_path),
        )
        try:
            return validate_kb_source_object_key(s3_key, kb_id=self.id)
        except ValueError as exc:
            raise RuntimeError(
                f"KnowledgeBase '{self.id}' received an invalid source object key for '{file_path.name}'"
            ) from exc

    async def _upload_source_bytes(self, content: str, *, filename: str, content_type: str) -> str | None:
        """Persist extracted/text source content and return the uploaded key."""
        if not self._db_backed:
            return None

        s3_key = await get_s3_service(self._storage_tenant()).upload_bytes(
            content.encode("utf-8"),
            "knowledge_bases",
            self.id,
            filename,
            metadata={"kb_id": self.id, "original_filename": filename},
            content_type=content_type,
        )
        try:
            return validate_kb_source_object_key(s3_key, kb_id=self.id)
        except ValueError as exc:
            raise RuntimeError(
                f"KnowledgeBase '{self.id}' received an invalid source object key for '{filename}'"
            ) from exc

    def _local_source_path_for(self, source_file: str) -> Path | None:
        """Resolve a loaded local document to its exact configured source path."""
        if not source_file or source_file.startswith(("http://", "https://")):
            return None

        try:
            source_identity = Path(source_file).expanduser().resolve(strict=False)
        except OSError:
            return None

        for configured_path in self.source_paths:
            if configured_path.startswith(("http://", "https://")):
                continue
            candidate = Path(configured_path).expanduser()
            try:
                if candidate.resolve(strict=False) == source_identity and candidate.is_file():
                    return candidate
            except OSError:
                continue
        return None

    def _chunking_overrides(self) -> Any:
        """KB-level chunking knobs that override per-document-type defaults.

        ``overlap`` is passed as the fraction so each chunker computes the
        absolute overlap from its resolved size — including the per-type YAML
        size when ``chunk_size`` is None (auto).
        """
        from framework.knowledge.chunking import ChunkingOverrides

        return ChunkingOverrides(
            chunk_size=self.chunk_size,
            overlap=self.overlap_percentage,
            strategy=self._resolved_chunking_strategy(),
        )

    def _create_chunking_config(self) -> Any:
        """Apply KB overrides to the source type's canonical chunking defaults."""
        return resolve_chunking_config(self.source_type, self._chunking_overrides())

    async def _prepare_embedding_model(self) -> None:
        prepare_model = getattr(self.embedder, "prepare_model", None)
        if not callable(prepare_model):
            return
        effective_model = await cast(Callable[[str | None], Awaitable[str]], prepare_model)(
            self._tenant or get_tenant_id()
        )
        if self._indexed_embedding_model is not None:
            self._embedding_model_mismatch = (
                effective_model if effective_model != self._indexed_embedding_model else None
            )
        self._prepared_embedding_model = effective_model

    def _current_embedding_model(self) -> str:
        embedder = self.embedder
        return (
            self._prepared_embedding_model
            or getattr(embedder, "effective_model", None)
            or getattr(embedder, "model", DEFAULT_EMBEDDING_MODEL)
        )

    async def _is_cache_valid(self) -> bool:
        """Check if KB already has data (no need to rebuild)."""
        if not hasattr(self.vector_db, "document_count"):
            return False
        count = await self.vector_db.document_count()
        if count <= 0:
            return False

        if self._db_backed:
            await self._prepare_embedding_model()

        get_fingerprints = getattr(self.vector_db, "cache_fingerprints", None)
        if callable(get_fingerprints):
            get_fingerprints_fn = cast(Callable[[], Awaitable[set[str]]], get_fingerprints)
            fingerprints = await get_fingerprints_fn()
            expected = build_kb_cache_fingerprint(self)
            if fingerprints != {expected}:
                if self._eval_source is not None:
                    return False
                # Legacy chunks predate fingerprint tracking. Stamp them in
                # place rather than re-embedding what we'd produce
                # identically — a real config change would have left a
                # different fingerprint, not no fingerprint at all.
                backfill_attr = getattr(self.vector_db, "backfill_cache_fingerprint", None)
                effective_model = self._current_embedding_model()
                configured_model = getattr(self.embedder, "model", None)
                if fingerprints == {MISSING_CACHE_FINGERPRINT} and effective_model != configured_model:
                    return False
                if fingerprints == {MISSING_CACHE_FINGERPRINT} and callable(backfill_attr):
                    backfill_fn = cast(Callable[[str], Awaitable[int]], backfill_attr)
                    stamped = await backfill_fn(expected)
                    logger.info(
                        f"KB '{self.name}' backfilled cache fingerprint on legacy chunks",
                        data={"kb_id": self.id, "fingerprint": expected, "rows_updated": stamped},
                    )
                else:
                    logger.info(
                        f"KB '{self.name}' cache fingerprint mismatch; rebuilding index",
                        data={"kb_id": self.id, "stored_fingerprints": sorted(fingerprints), "expected": expected},
                    )
                    return False

        cache_is_complete = await self._cache_covers_source_paths()
        if cache_is_complete:
            self._indexed_embedding_model = self._current_embedding_model()
            self._embedding_model_mismatch = None
        return cache_is_complete

    async def _cache_covers_source_paths(self) -> bool:
        """Validate source custody, or configured paths for explicitly untracked file KBs.

        A ``replace_files``/``remove_files`` rebuild that failed mid-write and
        was abandoned commits some documents and drops others while every
        surviving chunk still carries the current config fingerprint — the
        fingerprint check alone cannot see the hole. Website/url crawl sets
        legitimately vary, so only file-backed KBs carry the expectation.
        Paths recorded chunkless by the last completed build (empty
        extraction, vanished staging file) are excluded — a rebuild cannot
        produce documents for them, so demanding them would rebuild forever.
        """
        if self.source_type in {"website", "url"}:
            return True
        if callable(getattr(type(self.vector_db), "source_inventory_is_complete", None)):
            inventory_complete = await self.vector_db.source_inventory_is_complete()
            if inventory_complete is not None:
                return inventory_complete
        get_source_files = getattr(self.vector_db, "distinct_source_files", None)
        if not callable(get_source_files):
            return True
        get_source_files_fn = cast(Callable[[], Awaitable[set[str]]], get_source_files)
        indexed_source_files = await get_source_files_fn()
        configured = set(self.source_paths)
        represented = set(indexed_source_files)
        unexpected = []
        for source_file in indexed_source_files:
            belongs = source_file in configured
            archive_path = source_file
            while "!/" in archive_path:
                archive_path = archive_path.rsplit("!/", 1)[0]
                if archive_path.lower().endswith(".zip"):
                    represented.add(archive_path)
                    belongs = belongs or archive_path in configured
            if not belongs:
                unexpected.append(source_file)
        missing = sorted(configured - self._chunkless_source_paths - represented)
        if not missing and not unexpected:
            return True
        logger.info(
            f"KB '{self.name}' indexed documents do not match configured sources; rebuilding",
            event="kb_cache_incomplete",
            data={"kb_id": self.id, "missing_source_paths": missing, "unexpected_source_files": unexpected},
        )
        return False

    def _stamp_cache_fingerprint(self, documents: list[BaseDocument]) -> None:
        cache_fingerprint = build_kb_cache_fingerprint(self)
        for document in documents:
            if isinstance(document.metadata, dict):
                document.metadata["kb_cache_fingerprint"] = cache_fingerprint
                document.metadata.pop("kb_source_text", None)

    async def _persist_extracted_source_text(
        self,
        source: BaseKnowledgeSource,
        chunks: list[BaseDocument],
        *,
        source_file: str,
        document_id: str,
        original_key: str | None,
        file_hash: str,
    ) -> None:
        if not self._db_backed or not isinstance(source, FileKnowledgeSource):
            return
        document = source.get_source_document(source_file)
        if document.content is None:
            return
        reference = await persist_source_text(
            tenant_id=self._storage_tenant(),
            kb_id=self.id,
            document_id=document_id,
            original_key=validate_kb_source_object_key(original_key, kb_id=self.id),
            original_sha256=file_hash,
            processing_fingerprint=build_kb_cache_fingerprint(self),
            content=document.content,
        )
        for chunk in chunks:
            chunk.metadata["kb_source_text"] = reference.model_dump()

    def _create_vector_db(self) -> PGVectorDB:
        """Factory method to create the appropriate vector DB."""
        if self.vector_db_type != "pgvector":
            raise ValueError(f"Unsupported vector DB type: {self.vector_db_type}. Only 'pgvector' is supported.")

        # API verified: pgvector extension via asyncpg
        embedding_dim = None
        if hasattr(self.embedder, "get_embedding_dimension"):
            embedding_dim = self.embedder.get_embedding_dimension()

        return PGVectorDB(
            kb_id=self._id,
            table_name="kb_documents" if self._eval_source is None else self._eval_source.vector_table_name,
            embedding_dim=embedding_dim,
            additional_vector_fields=self.multi_vector_fields,
        )

    def _file_extraction_kwargs(self) -> dict[str, Any]:
        from framework.knowledge.sources.image_text import file_image_text_config

        config = file_image_text_config(self.source_config)
        return {
            "image_text": config,
            "tenant_id": self._storage_tenant() if config is not None else self._tenant or get_tenant_id(),
            "image_text_kb_id": self.id if config is not None else None,
        }

    def _create_source(self) -> BaseKnowledgeSource:
        """Factory method to create the appropriate knowledge source."""
        if self.source_type in REMOVED_SOURCE_TYPES:
            raise RemovedKnowledgeSourceTypeError(kb_name=self.name, source_type=self.source_type)
        if not self.source_paths:
            raise ValueError(f"No source paths provided for knowledge base '{self.name}'")

        enrichment_kwargs = self._enrichment_source_kwargs()

        if self.source_type == "website":
            if not self.source_paths or len(self.source_paths) != 1:
                raise ValueError("Website source type requires exactly one starting URL")

            website_cfg = self.source_config.get("website") or {}
            return WebsiteKnowledgeSource(
                url=self.source_paths[0],
                max_depth=website_cfg.get("max_crawl_depth", 3),
                max_pages=website_cfg.get("max_crawl_pages", 20),
                chunking_config=self._create_chunking_config(),
                delay_between_requests=website_cfg.get("crawl_delay", 1.0),
                exclude_patterns=website_cfg.get("exclude_patterns"),
                include_patterns=website_cfg.get("include_patterns"),
                **enrichment_kwargs,
            )
        # File-backed source types (file, pdf, docx, powerpoint/pptx, excel/xlsx) all share the
        # unified file source, which resolves per-extension extraction and chunking internally.
        return FileKnowledgeSource(
            paths=self.source_paths,
            chunking_overrides=self._chunking_overrides(),
            **self._file_extraction_kwargs(),
            **enrichment_kwargs,
        )

    @property
    def embedder(self) -> BaseEmbedder:
        """Get the embedder, creating if needed."""
        if self._embedder is None:
            model = self.embedding_model or DEFAULT_EMBEDDING_MODEL
            dimensions = DEFAULT_EMBEDDING_DIMENSION
            tenant_key = self._tenant or get_tenant_id() or "_default"
            resolve_tenant_model_policy = self.embedding_model is None
            key = (tenant_key, model, dimensions, resolve_tenant_model_policy)
            embedder = _shared_embedders.get(key)
            if embedder is None:
                embedder = LiteLLMEmbedder(
                    model=model,
                    dimensions=dimensions,
                    resolve_tenant_model_policy=resolve_tenant_model_policy,
                )
                _shared_embedders[key] = embedder
            self._embedder = embedder

        return self._embedder

    async def _attach_stored_embeddings(self, documents: list[BaseDocument]) -> None:
        """Attach stored vector embeddings for final MMR candidates."""
        if not documents:
            return
        fetch_embeddings = getattr(self.vector_db, "fetch_embeddings_by_ids", None)
        if fetch_embeddings is None:
            return
        embeddings = await fetch_embeddings([str(doc.id) for doc in documents if doc.id])
        for doc in documents:
            embedding = embeddings.get(str(doc.id))
            if embedding is not None:
                doc.metadata["embedding"] = embedding

    @property
    def source(self) -> BaseKnowledgeSource:
        """Get the knowledge source, creating if needed."""
        if self._source is None:
            self._source = self._create_source()
        return self._source

    @property
    def vector_db(self) -> PGVectorDB:
        """Get the vector database, creating if needed."""
        if self._vector_db is None:
            self._vector_db = self._create_vector_db()
        return self._vector_db

    @property
    def reranker(self) -> litellm_reranker.LiteLLMReranker | None:
        """Get the reranker, creating if needed."""
        if not self.reranker_model:
            return None

        if self._reranker is None:
            self._reranker = litellm_reranker.LiteLLMReranker(
                model=self.reranker_model,
                top_n=self.reranker_top_n,
            )

        return self._reranker

    @property
    def query_rewriter(self) -> LLMQueryRewriter | None:
        """Get query rewriter for conversation-aware query enhancement.

        Returns None when the LLM service isn't registered (e.g. during
        tests with partial bootstrapping). Callers gate on
        `bool(query_rewriter)`.
        """
        if self._query_rewriter is None:
            if not ServiceRegistry.has("llm_service"):
                return None
            self._query_rewriter = LLMQueryRewriter(llm_service=ServiceRegistry.get("llm_service"))
        return self._query_rewriter

    @property
    def contextual_processor(self) -> ContxtProcessor | None:
        """Get the contextual processor, creating if needed."""
        if self._contextual_processor is None and self.contextual_model:
            self._contextual_processor = ContxtProcessor(
                ContextualConfig(model=self.contextual_model, batch_size=self.contextual_batch_size)
            )
        return self._contextual_processor

    @property
    def id(self) -> str:
        """Get the unique ID of the knowledge base."""
        return self._id

    async def _require_eval_read_scope(self) -> None:
        from framework.evals.attempt import verify_eval_attempt
        from framework.evals.knowledge import knowledge_cache_namespace
        from framework.extensions.eval_environments import EvalEnvironmentAttemptPhase, EvalEnvironmentError

        namespace = knowledge_cache_namespace()
        if self._eval_source is not None:
            if namespace is None or namespace != self._eval_namespace:
                raise EvalEnvironmentError("eval knowledge instance is outside its bound generation")
            await verify_eval_attempt(EvalEnvironmentAttemptPhase.TOOL)
        elif namespace is not None:
            raise EvalEnvironmentError("public knowledge instance cannot serve a bound private eval")

    async def initialize(self, *, load_source: bool = True) -> set[str]:
        """
        Initialize the knowledge base (load embeddings, build vector DB).
        This method builds or loads the vector database from source files.

        Args:
            load_source: When True (default), source documents are loaded into
                the vector DB via ``build_or_load()``. Pass False when the
                caller will immediately invoke ``build_or_load(force_rebuild=True)``
            itself, to avoid double-crawling website sources.

        Returns:
            The document IDs indexed by this call. An empty set means the
            existing index was reused or initialization only opened the
            database connection.
        """
        if self.source_type in REMOVED_SOURCE_TYPES:
            raise RemovedKnowledgeSourceTypeError(kb_name=self.name, source_type=self.source_type)
        await self._require_eval_read_scope()
        if self._eval_source is not None:
            load_source = False
        async with self._init_lock:
            # Re-entry: connection already opened, but the new caller wants
            # source loading too. Promote by running ``build_or_load`` once
            # without re-running embedder / save / orchestrator setup. A
            # connection-only ``initialize(load_source=False)`` leaves
            # ``_initialized=True``, so a follow-up ``load_source=True``
            # call must still load sources here.
            if self._initialized:
                if load_source and self.source_paths and not self._source_loaded:
                    indexed_documents = await self.build_or_load()
                    self._source_loaded = True
                    return indexed_documents
                return set()

            await self.embedder.initialize()  # type: ignore[attr-defined]

            if not self._db_backed:
                await self.save_to_database()

            if self._db_backed:
                await self._prepare_embedding_model()

            indexed_documents: set[str] = set()
            if load_source and self.source_paths:
                indexed_documents = await self.build_or_load()
                self._source_loaded = True
            elif self._db_backed and self.vector_db_type == "pgvector":
                # Runtime-only loads still need the vector DB connection so the
                # active embedding model can be compared with stored chunks.
                self._vector_db = self._create_vector_db()
                count = await self.vector_db.document_count()
                if self._eval_source is not None and (
                    (count == 0 and self.source_paths) or (count > 0 and not await self._is_cache_valid())
                ):
                    raise ValueError("eval knowledge index is missing or has a stale fingerprint")
                if self._eval_source is None and count > 0 and not await self._is_cache_valid():
                    effective_model = self._current_embedding_model()
                    # Runtime-only KBs have no source to rebuild from, so an
                    # invalid cache has to fail closed.
                    self._embedding_model_mismatch = effective_model
                if self._eval_source is not None:
                    self._source_loaded = True

            self._search_orchestrator = SearchOrchestrator(self)

            self._initialized = True
            return indexed_documents

    async def close(self) -> None:
        """Release resources created by this KB instance."""
        resources = [self._vector_db, self._source, self._embedder, self._reranker, self._contextual_processor]
        for resource in resources:
            if resource is None:
                continue
            close = getattr(resource, "close", None) or getattr(resource, "aclose", None)
            if not callable(close):
                continue
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception as e:  # noqa: BLE001 — teardown must not mask registry replacement
                logger.warning(f"Failed to close KB resource for '{self.name}': {e}")

    async def build_or_load(
        self,
        *,
        force_rebuild: bool = False,
        allow_partial_website_crawl: bool = False,
        managed_sources: dict[str, SourceFileRecord] | None = None,
        creation_ownership: CreationWorkerOwnership | None = None,
        job_ownership: BatchJobOwnership | None = None,
        initial_build: bool = False,
    ) -> set[str]:
        """
        Loads the vector DB from cache if valid, otherwise builds it from source.

        Returns the document IDs indexed during this run. Cache hits return an
        empty set because no source documents were reprocessed.

        Provisional website creation may explicitly accept usable pages from a
        partial crawl. A creation job's ``initial_build`` of an empty knowledge
        base adds its readable files and records unreadable ones as failed.
        Published rebuilds keep the strict, replace-all default.
        """
        if self._eval_source is not None:
            raise ValueError("eval knowledge indexes must be prepared before reads; rebuild is forbidden")
        if allow_partial_website_crawl and (self.source_type != "website" or not force_rebuild):
            raise ValueError("Partial website crawls require an explicit website rebuild")
        if job_ownership is not None and (
            managed_sources is None or not force_rebuild or creation_ownership is not None
        ):
            raise ValueError("A reindex job must rebuild a complete managed source snapshot")
        if initial_build and job_ownership is None:
            raise ValueError("An initial build must run under its creation job's claim")
        if not self.source_paths and managed_sources is None:
            self._source = None
            self._vector_db = self._create_vector_db()
            self._last_build_chunk_count = None
            return set()

        try:
            self._last_build_chunk_count = None
            if force_rebuild and self._db_backed:
                await self._prepare_embedding_model()
            source_records: dict[str, SourceFileRecord] = {}
            source_hashes: dict[str, str] = {}
            if managed_sources is not None:
                if not managed_sources or self.source_type in {"url", "website"}:
                    raise ValueError("Managed file processing requires a non-empty file source snapshot")
                fingerprint = build_kb_cache_fingerprint(self)
                for local_path, record in managed_sources.items():
                    if (
                        str(record.kb_id) != self.id
                        or record.state != "processing"
                        or record.processing_fingerprint != fingerprint
                        or record.source_file in source_records
                    ):
                        raise SourceGenerationConflict(
                            "Managed files must be uniquely claimed for these processing settings"
                        )
                    source_records[record.source_file] = record
                    source_hashes[record.source_file] = verify_local_source_file(local_path, record)
            if (
                managed_sources is None
                and not force_rebuild
                and not self._force_rebuild_after_failure
                and await self._is_cache_valid()
            ):
                await self.vector_db.load("")
                return set()

            indexed_document_ids: set[str] = set()
            docs_to_embed: list[BaseDocument] = []
            self._source = (
                FileKnowledgeSource(
                    paths=list(managed_sources),
                    file_sources=managed_sources,
                    chunking_overrides=self._chunking_overrides(),
                    **self._file_extraction_kwargs(),
                    **self._enrichment_source_kwargs(),
                )
                if managed_sources is not None
                else self._create_source()
            )
            self._vector_db = self._create_vector_db()

            source_loader = self.source.load()
            async for doc in source_loader:  # type: ignore
                docs_to_embed.append(doc)

            if (
                job_ownership is not None
                and not initial_build
                and cast(FileKnowledgeSource, self._source).extraction_errors
            ):
                raise ValueError("Some files could not be read; the existing index was preserved")

            crawl_errors = getattr(self._source, "crawl_errors", [])
            crawl_error_count = len(crawl_errors)
            if self.source_type == "website" and crawl_error_count and not allow_partial_website_crawl:
                logger.warning(
                    f"Website-source rebuild for KB '{self.name}' aborted after crawl errors; "
                    "preserving the existing index",
                    data={"kb_id": self.id, "crawl_errors": crawl_error_count},
                )
                return set()

            if self.source_type == "website" and crawl_error_count and allow_partial_website_crawl:
                fingerprints = await self.vector_db.cache_fingerprints()
                if fingerprints and fingerprints != {build_kb_cache_fingerprint(self)}:
                    raise ValueError(
                        "Partial website crawl cannot replace changed indexing settings; existing index preserved"
                    )

            if docs_to_embed:
                if not self._db_backed:
                    raise RuntimeError(
                        f"KnowledgeBase '{self.id}' must be persisted before source documents can be indexed"
                    )
                self._apply_global_chunk_numbering(docs_to_embed)
                vectors = await self._embed_chunks(docs_to_embed)
                final_docs = vectors.chunks

                doc_groups = defaultdict(list)
                for i, doc in enumerate(final_docs):
                    src_file = (
                        doc.metadata.get("source_file")
                        or doc.metadata.get("filename")
                        or (doc.id.rsplit("_", 1)[0] if "_" in doc.id else "unknown")
                    )
                    doc_groups[src_file].append((i, doc))

                document_batches: list[DocumentChunkBatch] = []
                for source_file, doc_indices in doc_groups.items():
                    doc_chunks = [doc for _, doc in doc_indices]
                    doc_embeddings = [vectors.embeddings[i] for i, _ in doc_indices]
                    doc_title_embeddings = None
                    if vectors.title_embeddings is not None:
                        doc_title_embeddings = [vectors.title_embeddings[i] for i, _ in doc_indices]

                    doc_additional_field_embeddings: dict[str, list[list[float] | None]] | None = None
                    if vectors.field_embeddings:
                        doc_additional_field_embeddings = {}
                        for field, embs in vectors.field_embeddings.items():
                            doc_additional_field_embeddings[field] = [embs[i] for i, _ in doc_indices]

                    effective_source_file = doc_chunks[0].metadata.get("source_file") if doc_chunks else source_file
                    source_path = self._local_source_path_for(effective_source_file)

                    file_hash = None
                    extracted_source_content: str | None = None
                    if self.source_type in {"url", "website"}:
                        source_document = self.source.get_source_document(effective_source_file)
                        if source_document.content is None:
                            raise SourceDocumentUnavailableError(
                                f"knowledge source did not publish extracted content for '{effective_source_file}'"
                            )
                        extracted_source_content = source_document.content
                        file_hash = hashlib.sha256(extracted_source_content.encode()).hexdigest()
                    elif source_path is None:
                        try:
                            source_document = self.source.get_source_document(effective_source_file)
                        except SourceDocumentUnavailableError:
                            pass
                        else:
                            source_path = source_document.local_path

                    source_record = source_records.get(effective_source_file)
                    if source_record is not None:
                        file_hash = source_hashes[effective_source_file]
                    elif source_path is not None:
                        try:
                            with source_path.open("rb") as f:
                                file_hash = hashlib.sha256(f.read()).hexdigest()
                        except OSError:
                            pass

                    if not file_hash:
                        raise SourceDocumentUnavailableError(
                            f"knowledge source did not publish an exact source document for '{effective_source_file}'"
                        )

                    canonical_key = f"{self.id}/{effective_source_file}"
                    document_uuid = uuid.uuid5(uuid.NAMESPACE_URL, canonical_key).hex

                    document_id = (
                        source_record.document_id
                        if source_record is not None
                        else _document_id_for_source_identity(effective_source_file)
                    )
                    indexed_document_ids.add(document_id)

                    s3_key: str | None = None
                    if source_record is not None:
                        s3_key = source_record.object_key
                    elif self.source_type in {"url", "website"}:
                        if extracted_source_content is None:
                            raise SourceDocumentUnavailableError(
                                f"knowledge source did not publish an extracted document for '{effective_source_file}'"
                            )
                        s3_key = await self._upload_source_bytes(
                            extracted_source_content,
                            filename=f"{document_id}.txt",
                            content_type="text/plain",
                        )
                    else:
                        if source_path is not None:
                            s3_key = await self._upload_local_source_object(source_path)

                    if not s3_key:
                        raise RuntimeError(
                            f"KnowledgeBase '{self.id}' could not persist source object for '{effective_source_file}'"
                        )

                    for _idx, _chunk in enumerate(doc_chunks):
                        _chunk.id = f"{self.id}:{document_uuid}:{_idx}"
                        _chunk.metadata["chunk_index"] = _idx
                        _chunk.metadata["document_uuid"] = document_uuid
                        _chunk.metadata["source_file"] = effective_source_file
                    self._stamp_cache_fingerprint(doc_chunks)
                    await self._persist_extracted_source_text(
                        self.source,
                        doc_chunks,
                        source_file=effective_source_file,
                        document_id=document_id,
                        original_key=s3_key,
                        file_hash=file_hash,
                    )

                    document_batches.append(
                        DocumentChunkBatch(
                            document_id=document_id,
                            chunks=doc_chunks,
                            embeddings=doc_embeddings,
                            file_hash=file_hash,
                            s3_key=s3_key,
                            source_file=effective_source_file,
                            title_embeddings=doc_title_embeddings,
                            additional_field_embeddings=doc_additional_field_embeddings,
                            source_version=(
                                SourceVersion(document_id=document_id, generation=source_record.generation)
                                if source_record is not None
                                else None
                            ),
                        )
                    )

                if self.source_type == "website" and force_rebuild:
                    # An incomplete crawl cannot establish that an unseen page was removed.
                    # Publish successful pages together while retaining all unseen evidence.
                    publish = (
                        self.vector_db.add_document_chunk_batches
                        if crawl_error_count
                        else self.vector_db.replace_all_document_chunks
                    )
                    self._last_rebuild_deleted_chunks = await publish(
                        document_batches, creation_ownership=creation_ownership
                    )
                elif managed_sources is None:
                    for batch in document_batches:
                        await self.vector_db.add_document_chunks(
                            document_id=batch.document_id,
                            chunks=batch.chunks,
                            embeddings=batch.embeddings,
                            file_hash=batch.file_hash,
                            s3_key=batch.s3_key,
                            source_file=batch.source_file,
                            title_embeddings=batch.title_embeddings,
                            additional_field_embeddings=batch.additional_field_embeddings,
                            creation_ownership=creation_ownership,
                        )
                self._last_build_chunk_count = (
                    await self.vector_db.document_count()
                    if self.source_type == "website" and crawl_error_count
                    else len(final_docs)
                )

            built_source_files = {
                source_file
                for doc in docs_to_embed
                if isinstance(doc.metadata, dict) and (source_file := doc.metadata.get("source_file"))
            }
            if managed_sources is not None:
                for local_path, record in managed_sources.items():
                    if verify_local_source_file(local_path, record) != source_hashes[record.source_file]:
                        raise SourceGenerationConflict("Retained source changed while its chunks were processed")
                extraction_errors = cast(FileKnowledgeSource, self._source).extraction_errors
                if not docs_to_embed:
                    document_batches = []
                    self._last_build_chunk_count = 0
                document_batches.extend(
                    DocumentChunkBatch(
                        document_id=record.document_id,
                        chunks=[],
                        embeddings=[],
                        file_hash=source_hashes[record.source_file],
                        s3_key=record.object_key,
                        source_file=record.source_file,
                        source_version=SourceVersion(document_id=record.document_id, generation=record.generation),
                    )
                    for record in source_records.values()
                    if record.source_file not in built_source_files and record.source_file not in extraction_errors
                )
                if document_batches:
                    if job_ownership is not None and not initial_build:
                        await self.vector_db.replace_all_document_chunks(document_batches, job_ownership=job_ownership)
                    else:
                        await self.vector_db.add_document_chunk_batches(
                            document_batches, creation_ownership=creation_ownership, job_ownership=job_ownership
                        )
                await fail_source_processing(
                    kb_id=uuid.UUID(self.id),
                    creation_ownership=creation_ownership,
                    job_ownership=job_ownership,
                    failures=[
                        SourceProcessingFailure(
                            document_id=source_records[source_file].document_id,
                            generation=source_records[source_file].generation,
                            error_message=message,
                        )
                        for source_file, message in extraction_errors.items()
                    ],
                )
            else:
                self._chunkless_source_paths = {
                    path for path in self.source_paths if not _source_path_is_represented(path, built_source_files)
                }
            if docs_to_embed and self.enrichment_schema is not None:
                self.enrichment_completed_at = datetime.now(timezone.utc)
                if self._db_backed:
                    try:
                        await mark_enrichment_completed(self._id, self.enrichment_completed_at)
                    except (sa.exc.SQLAlchemyError, RuntimeError) as e:
                        logger.warning(f"Failed to persist enrichment completion timestamp for KB '{self._id}': {e}")
            self._force_rebuild_after_failure = False
            self._indexed_embedding_model = self._current_embedding_model()
            self._embedding_model_mismatch = None
            if self.source_type == "website" and indexed_document_ids:
                self.source_config["website_crawl"] = {
                    "warning_count": crawl_error_count,
                    "warnings": redact_value(crawl_errors[:20], max_items=20, max_string=1024),
                }
                if crawl_error_count:
                    logger.warning(
                        f"Website build for KB '{self.name}' accepted a partial crawl",
                        event="knowledge.website.partial_crawl_accepted",
                        data={"kb_id": self.id, "crawl_errors": crawl_error_count},
                    )
            return indexed_document_ids
        except Exception:
            # A partial build leaves ``_vector_db`` referencing a half-populated
            # index; reset state and force the next caller past the cache gate
            # so it does a clean rebuild rather than accepting stale chunks.
            # Re-raise so the failure surfaces to the caller instead of
            # silently leaving a broken KB.
            self._vector_db = None
            self._source_loaded = False
            self._force_rebuild_after_failure = True
            raise

    async def append_files(self, new_paths: list[str]) -> None:
        if not new_paths:
            return
        for path in new_paths:
            await self.add_content(path=path, skip_if_exists=True)

    async def replace_files(self, replacement_paths: list[str]) -> None:
        await self._rebuild_with_source_paths(list(replacement_paths or []))

    async def remove_files(self, remove_paths: list[str]) -> None:
        if not remove_paths:
            return
        remove_set = set(remove_paths)
        await self._rebuild_with_source_paths([p for p in self.source_paths if p not in remove_set])

    async def _rebuild_with_source_paths(self, new_source_paths: list[str]) -> None:
        """Force-rebuild against ``new_source_paths``, then drop orphans and persist.

        A failed rebuild restores the previous in-memory source state and
        re-raises, so neither the vector DB cleanup nor ``save_to_database``
        can run against a claim the index does not back. A rebuild that
        indexes nothing while source paths remain is treated the same way:
        the local scan found no source bytes (vanished upload staging,
        S3-key source paths), and letting it proceed would orphan-clean
        every remaining document and its S3 source object.
        """
        pre_existing = await self._snapshot_existing_documents()
        previous_source_paths = list(self.source_paths)
        previous_source = self._source
        previous_source_loaded = self._source_loaded
        self.source_paths = new_source_paths
        self._source = self._create_source() if self.source_paths else None
        try:
            indexed = await self.build_or_load(force_rebuild=True)
            if self.source_paths and not indexed:
                raise ValueError("source rebuild produced no searchable documents")
        except Exception:
            self.source_paths = previous_source_paths
            self._source = previous_source
            self._source_loaded = previous_source_loaded
            raise
        await self._cleanup_orphans_against_indexed(pre_existing, indexed)
        if self._db_backed:
            await self.save_to_database(processing_status="ready")

    async def _snapshot_existing_documents(self) -> list[dict[str, Any]]:
        """Capture full doc info (incl. document_id + s3_key) before a rebuild.

        Pairs with ``_cleanup_orphans_against_indexed`` to drop documents that
        ``build_or_load`` did not re-index. Using ``build_or_load``'s return
        value as the "should still exist" set handles indirection that
        path→document_id derivation can't — e.g. zip-extracted docs whose
        ``document_id`` is the extracted filename, not the zip basename.
        """
        if self.vector_db_type != "pgvector":
            return []
        try:
            return list(await self.vector_db.list_documents())
        except Exception as e:  # noqa: BLE001 — list_documents may hit a fresh KB before bootstrap
            logger.warning(f"Could not list existing documents for orphan snapshot in KB '{self.id}': {e}")
            return []

    async def _cleanup_orphans_against_indexed(
        self,
        pre_existing: list[dict[str, Any]],
        indexed_doc_ids: set[str],
    ) -> None:
        """Drop pre-rebuild docs that ``build_or_load`` did not re-index."""
        if not pre_existing or self.vector_db_type != "pgvector":
            return
        orphans = [doc for doc in pre_existing if doc.get("document_id") and doc["document_id"] not in indexed_doc_ids]
        await self._cleanup_orphan_documents(orphans)

    async def _cleanup_orphan_documents(self, orphans: list[dict[str, Any]]) -> None:
        """Delete chunks + S3 objects for documents that are no longer referenced."""
        if not orphans:
            return

        for doc in orphans:
            document_id = doc.get("document_id")
            if not document_id:
                continue
            try:
                await self.vector_db.delete_document_chunks(document_id)
            except Exception as e:  # noqa: BLE001 — log + continue so one failure doesn't block S3 cleanup
                logger.warning(f"Failed to delete orphan chunks for document '{document_id}' in KB '{self.id}': {e}")

        candidate_s3_keys = list(dict.fromkeys(doc["s3_key"] for doc in orphans if doc.get("s3_key")))
        if not candidate_s3_keys:
            return

        try:
            remaining_documents = await self.vector_db.list_documents()
        except Exception as e:  # noqa: BLE001 — preserve source objects when live-reference verification is unavailable
            logger.warning(
                f"Could not verify live S3 references while cleaning orphan documents in KB '{self.id}': {e}"
            )
            return
        live_s3_keys = {doc["s3_key"] for doc in remaining_documents if doc.get("s3_key")}
        orphan_s3_keys = [s3_key for s3_key in candidate_s3_keys if s3_key not in live_s3_keys]
        if not orphan_s3_keys:
            return

        tenant = get_current_tenant()
        if not tenant:
            logger.warning(
                f"Tenant context missing while cleaning {len(orphan_s3_keys)} orphan S3 keys for KB '{self.id}'"
            )
            return
        try:
            deleted = await get_s3_service(tenant).delete_kb_files(kb_id=self.id, s3_keys=orphan_s3_keys)
            logger.info(f"Deleted {deleted}/{len(orphan_s3_keys)} orphan S3 objects for KB '{self.id}'")
        except Exception as e:  # noqa: BLE001 — best-effort cleanup; matches chunk-deletion block above. Catches botocore ClientError/BotoCoreError (access denied, invalid bucket) without crashing replace_files/remove_files after a successful vector DB rebuild.
            logger.warning(f"Failed to delete orphan S3 objects for KB '{self.id}': {e}")

    async def process_file_incrementally(
        self,
        s3_key: str,
        force_reprocess: bool = False,
        skip_if_exists: bool = False,
        source_file: str | None = None,
        source_record: SourceFileRecord | None = None,
        job_ownership: BatchJobOwnership | None = None,
    ) -> dict[str, Any]:
        """Process a single file incrementally with change detection."""
        # API verified: boto3 S3 client v1.26+
        tenant = get_current_tenant()
        if not tenant:
            raise RuntimeError(f"Tenant context required to process S3 file '{s3_key}' for KB '{self.id}'")
        if source_record is not None:
            if (
                str(source_record.kb_id) != self.id
                or source_record.object_key != s3_key
                or source_record.processing_fingerprint != build_kb_cache_fingerprint(self)
            ):
                raise SourceGenerationConflict("Source does not match this knowledge base and its processing settings")
            if source_record.state in {"indexed", "empty"}:
                return {
                    "status": "skipped" if source_record.state == "indexed" else "skipped_empty",
                    "document_id": source_record.document_id,
                    "file_hash": source_record.checksum_sha256,
                    "chunk_count": source_record.chunk_count,
                    "s3_key": source_record.object_key,
                }
            if source_record.state != "processing":
                raise SourceGenerationConflict("Source must be claimed before it can be processed")
            if source_file is not None and source_file != source_record.source_file:
                raise SourceGenerationConflict("Source identity differs from the admitted file")
        s3_service = get_s3_service(tenant)
        document_id = source_record.document_id if source_record else _document_id_for_source_identity(s3_key)
        indexed_source_file = source_record.source_file if source_record else (source_file or s3_key)
        source_version = (
            SourceVersion(document_id=document_id, generation=source_record.generation) if source_record else None
        )

        local_path = await s3_service.download_kb_file(s3_key)

        try:
            if source_record is not None:
                file_hash = verify_local_source_file(local_path, source_record)
            else:
                with open(local_path, "rb") as f:
                    file_hash = hashlib.sha256(f.read()).hexdigest()

            if not force_reprocess and source_record is None:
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

            source = FileKnowledgeSource(
                paths=[local_path],
                file_sources={local_path: source_record} if source_record is not None else None,
                chunking_overrides=self._chunking_overrides(),
                **self._file_extraction_kwargs(),
                **self._enrichment_source_kwargs(),
            )

            chunks = []
            async for doc in source.load():
                chunks.append(doc)

            if source.extraction_errors:
                raise IndexingError(source.extraction_errors[indexed_source_file], document_path=local_path)
            if not chunks:
                os.remove(local_path)
                if source_version is not None:
                    await self.vector_db.publish_empty_source(
                        version=source_version,
                        s3_key=s3_key,
                        source_file=indexed_source_file,
                        file_hash=file_hash,
                        job_ownership=job_ownership,
                    )
                else:
                    await self.vector_db.delete_document_chunks(document_id)
                # Zero extractable chunks (image-only PDF, empty sheet) is a
                # permanent property of the stored file, not a processing
                # error. Build and ingest already tolerate it as a skip; the
                # durable reindex must be able to as well, or the job re-fails
                # at this file forever and ``needs_reindex`` never clears.
                return {
                    "status": "skipped_empty",
                    "message": "No chunks extracted from file",
                    "document_id": document_id,
                    "file_hash": file_hash,
                    "chunk_count": 0,
                    "s3_key": s3_key,
                }

            for chunk in chunks:
                chunk.metadata["source_file"] = indexed_source_file
                if source_record is not None:
                    if source_record.original_filename is not None:
                        chunk.metadata["original_filename"] = source_record.original_filename
                    if source_record.size_bytes is not None:
                        chunk.metadata["metadata_file_size"] = source_record.size_bytes
                    if source_record.media_type is not None:
                        chunk.metadata["media_type"] = source_record.media_type

            vectors = await self._embed_chunks(chunks)
            chunks = vectors.chunks

            existing = (
                source_record.published_generation is not None
                if source_record
                else await self.vector_db.document_exists(document_id)
            )
            status = "updated" if existing else "added"

            self._stamp_cache_fingerprint(chunks)

            await self._persist_extracted_source_text(
                source,
                chunks,
                source_file=indexed_source_file if source_record is not None else str(local_path),
                document_id=document_id,
                original_key=s3_key,
                file_hash=file_hash,
            )

            await self.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=vectors.embeddings,
                file_hash=file_hash,
                s3_key=s3_key,
                source_file=indexed_source_file,
                title_embeddings=vectors.title_embeddings,
                additional_field_embeddings=vectors.field_embeddings,
                source_version=source_version,
                job_ownership=job_ownership,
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
            if Path(local_path).exists():
                os.remove(local_path)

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
            result = await self.process_file_incrementally(s3_key=s3_key, force_reprocess=force_reprocess)
            if result.get("status") != "error":
                if result["status"] == "skipped_empty":
                    self._chunkless_source_paths.add(s3_key)
                else:
                    self._chunkless_source_paths.discard(s3_key)
                await self._remember_source_path(s3_key)
            return result

        elif path:
            file_path = Path(path)
            if not file_path.exists():
                return {"status": "error", "message": f"File not found: {path}"}

            with open(file_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()

            document_id = _document_id_for_source_identity(str(file_path))
            existing = await self.vector_db.get_document_info(document_id) if self._db_backed else None
            if (
                skip_if_exists
                and not force_reprocess
                and existing
                and existing.get("file_hash") == file_hash
                and (not self._db_backed or existing.get("s3_key"))
            ):
                await self._remember_source_path(str(file_path))
                return {
                    "status": "skipped",
                    "message": "Content already exists (hash match)",
                    "document_id": document_id,
                    "file_hash": file_hash,
                }

            source = FileKnowledgeSource(
                paths=[str(file_path)],
                chunking_overrides=self._chunking_overrides(),
                enrichment_schema=self.enrichment_schema,
                kb_metadata=metadata or {},
                **self._file_extraction_kwargs(),
            )

            chunks = []
            async for doc in source.load():
                chunks.append(doc)

            if not chunks:
                return {"status": "error", "message": "No chunks extracted from file"}

            vectors = await self._embed_chunks(chunks)
            chunks = vectors.chunks
            self._stamp_cache_fingerprint(chunks)
            s3_key = await self._upload_local_source_object(file_path)

            try:
                await self._persist_extracted_source_text(
                    source,
                    chunks,
                    source_file=str(file_path),
                    document_id=document_id,
                    original_key=s3_key,
                    file_hash=file_hash,
                )
                await self.vector_db.add_document_chunks(
                    document_id=document_id,
                    chunks=chunks,
                    embeddings=vectors.embeddings,
                    file_hash=file_hash,
                    s3_key=s3_key,
                    source_file=str(file_path),
                    title_embeddings=vectors.title_embeddings,
                    additional_field_embeddings=vectors.field_embeddings,
                )
            except Exception:  # noqa: BLE001 - compensate the uploaded object, then preserve the indexing failure
                if s3_key and existing is None:
                    try:
                        await get_s3_service(self._storage_tenant()).delete_file(s3_key)
                    except Exception as cleanup_error:  # noqa: BLE001 - cleanup must not mask the indexing failure
                        logger.warning(
                            f"Failed to delete unindexed source object '{s3_key}' for KB '{self.id}': {cleanup_error}"
                        )
                raise

            await self._remember_source_path(str(file_path))

            return {
                "status": "added",
                "document_id": document_id,
                "chunk_count": len(chunks),
                "file_hash": file_hash,
                "s3_key": s3_key,
            }

        elif url:
            return {"status": "error", "message": "URL support not yet implemented. Use create-from-files endpoint."}

        elif text:
            text_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
            document_id = f"text_{text_hash}"

            if skip_if_exists and not force_reprocess:
                existing = await self.vector_db.get_document_info(document_id)
                if existing and (not self._db_backed or existing.get("s3_key")):
                    return {
                        "status": "skipped",
                        "message": "Text content already exists",
                        "document_id": document_id,
                    }

            chunk_cfg = self._create_chunking_config()
            chunker = DocumentSplitter.create_chunker(chunk_cfg)

            chunk_metadata = metadata or {}
            chunk_metadata["source_file"] = f"text_{text_hash}.txt"
            chunk_metadata["document_type"] = "text"

            chunks = await chunker.chunk_text_with_metadata(text=text, file_path=None, metadata=chunk_metadata)

            if not chunks:
                return {"status": "error", "message": "No chunks extracted from text"}

            await self.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await self.embedder.embed_documents(contents)
            self._stamp_cache_fingerprint(chunks)

            file_hash = hashlib.sha256(text.encode()).hexdigest()
            s3_key = await self._upload_source_bytes(
                text,
                filename=f"text_{text_hash}.txt",
                content_type="text/plain",
            )
            await self.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                s3_key=s3_key,
                source_file=f"text_{text_hash}.txt",
            )

            await self._remember_source_path(f"text_{text_hash}.txt")

            return {
                "status": "added",
                "document_id": document_id,
                "chunk_count": len(chunks),
                "file_hash": file_hash,
                "s3_key": s3_key,
            }

        return {"status": "error", "message": "No content source provided"}

    async def _remember_source_path(self, source_path: str) -> None:
        if source_path not in self.source_paths:
            self.source_paths.append(source_path)
            self._source = None
        if self._db_backed:
            await self.save_to_database(processing_status="ready")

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
        self._stamp_cache_fingerprint(documents)

        await self.embedder.initialize()
        contents = [doc.content for doc in documents]
        embeddings = await self.embedder.embed_documents(contents)

        content_str = "".join(contents)
        file_hash = hashlib.sha256(content_str.encode()).hexdigest()
        s3_key = await self._upload_source_bytes(
            content_str,
            filename=f"{content_hash}.txt",
            content_type="text/plain",
        )

        existing = await self.vector_db.document_exists(document_id)

        await self.vector_db.add_document_chunks(
            document_id=document_id,
            chunks=documents,
            embeddings=embeddings,
            file_hash=file_hash,
            s3_key=s3_key,
            source_file=content_hash,
        )
        await self._remember_source_path(content_hash)

        return {
            "status": "updated" if existing else "added",
            "document_id": document_id,
            "chunk_count": len(documents),
            "file_hash": file_hash,
            "s3_key": s3_key,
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

    async def delete_by_metadata(self, metadata_filter: dict) -> int:
        return await self.vector_db.delete_by_metadata(metadata_filter)

    async def _embed_chunks(self, documents: list[BaseDocument]) -> _ChunkVectors:
        """Contextualize chunks, then embed their content and every configured field vector.

        Every indexing path uses this, so a chunk gets the same vectors however
        its file arrived. Chunk contents plus every non-empty optional field
        value go into ONE embed_documents call so tenant budget/RPM capacity is
        reserved once per logical request (mirroring the chat path); the
        embedder batches internally.
        """
        final_docs = await self._apply_contextual_retrieval(documents)
        contents = [doc.content.replace("\x00", "\ufffd") for doc in final_docs]

        await self.embedder.initialize()  # type: ignore[attr-defined]

        texts_to_embed = list(contents)
        optional_field_positions: dict[str, list[tuple[int, int]]] = {}

        def _queue_optional_values(field_key: str, values: list[Any]) -> None:
            positions: list[tuple[int, int]] = []
            for value_index, value in enumerate(values):
                if isinstance(value, str):
                    text = value.strip()
                elif value is None:
                    text = ""
                else:
                    text = str(value).strip()
                if text:
                    positions.append((value_index, len(texts_to_embed)))
                    texts_to_embed.append(text)
            optional_field_positions[field_key] = positions

        if self.multi_vector_fields:
            requested_fields = set(self.multi_vector_fields)
            if requested_fields & {"title", "section_title"}:
                titles = [d.metadata.get("document_title") or d.metadata.get("section_title") or "" for d in final_docs]
                _queue_optional_values("title", titles)

            for field in self.multi_vector_fields:
                if field in ("title", "section_title"):
                    continue
                _queue_optional_values(field, [d.metadata.get(field, "") for d in final_docs])

        # Retry transient errors with backoff so a single blip doesn't
        # terminalize the whole build (same shape as the enrichment
        # processor). RetryManager's default list retries only typed
        # transient errors; auth errors and framework budget errors
        # (RuntimeError subclasses) propagate immediately.
        retry_config = RetryManager.configure_retry(
            strategy=RetryStrategy.EXPONENTIAL,
            max_retries=3,
        )
        all_embeddings = await RetryManager.execute_with_retry(
            self.embedder.embed_documents,
            retry_config,
            texts_to_embed,
        )
        if len(all_embeddings) != len(texts_to_embed):
            raise RuntimeError(
                f"Embedding provider returned {len(all_embeddings)} vectors for {len(texts_to_embed)} texts"
            )

        title_embeddings: list[list[float] | None] | None = None
        field_embeddings: dict[str, list[list[float] | None]] = {}
        for field_key, positions in optional_field_positions.items():
            values: list[list[float] | None] = [None] * len(final_docs)
            for value_index, text_index in positions:
                values[value_index] = all_embeddings[text_index]
            if field_key == "title":
                title_embeddings = values
            else:
                field_embeddings[field_key] = values
        return _ChunkVectors(
            chunks=final_docs,
            embeddings=all_embeddings[: len(contents)],
            title_embeddings=title_embeddings,
            field_embeddings=field_embeddings,
        )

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
            if mode in ("prepend", "field"):
                processed_chunks = await self.contextual_processor.process_document(
                    document_content=document_content,
                    chunks=chunks,
                    document_id=source_file,
                )
                if mode == "prepend":
                    processed_docs.extend(processed_chunks)
                else:  # field
                    ctx_by_id: dict[str, str] = {}
                    for pc in processed_chunks:
                        ctx = (pc.metadata or {}).get("context", "")  # type: ignore[union-attr]
                        if ctx and isinstance(ctx, str):
                            ctx = ctx.strip()
                            if len(ctx) > self.context_max_chars:
                                ctx = ctx[: self.context_max_chars].rstrip()
                        ctx_by_id[pc.id] = ctx

                    for c in chunks:
                        c.metadata["context"] = ctx_by_id.get(c.id, "")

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
                overview_doc = BaseDocument(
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
                doc.metadata["chunk_index"] = global_chunk_index
                doc.metadata["kb_chunk_index"] = global_chunk_index
                doc.metadata["total_kb_chunks"] = total_chunks
                global_chunk_index += 1

    async def search(
        self,
        query: str,
        params: SearchParams | None = None,
        timeout_seconds: float | None = None,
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

            # With explicit params (MMR applies to semantic-only search)
            params = SearchParams(top_k=10, search_type="semantic", enable_mmr=True)
            results = await kb.search("my query", params=params)

            # With default params
            results = await kb.search("my query")
        """
        await self._require_eval_read_scope()
        if self._initialized:
            await self._prepare_embedding_model()
        if self._embedding_model_mismatch:
            raise SearchError(
                message=(
                    "Knowledge base index is out of date or incomplete. Update this knowledge base before searching."
                ),
                kb_name=self.name,
                retryable=False,
            )
        if timeout_seconds is None:
            timeout_seconds = float(get_performance_constant("default_search_timeout", 25.0))
        try:
            return await asyncio.wait_for(
                self._search_impl(query=query, params=params),
                timeout=timeout_seconds,
            )
        except TimeoutError as e:
            raise SearchTimeoutError(
                message=f"Knowledge base search timed out after {timeout_seconds:g}s",
                query=query,
                search_type=str(params.search_type if params else "unknown"),
                kb_name=self.name,
                details={"timeout_seconds": timeout_seconds},
            ) from e

    async def _search_impl(
        self,
        query: str,
        params: SearchParams | None = None,
    ) -> list[Document]:
        _kb_search_start = time.perf_counter()

        # Use default params if none provided
        if params is None:
            params = SearchParams()

        # Set the query on params (SearchParams now includes query field)
        params.query = query
        requested_top_k = params.top_k
        principal = get_auth_principal()
        denied_document_ids = (
            runtime_denied_managed_file_document_ids(principal, kb_id=str(self.id)) if principal is not None else []
        )
        denied_file_names = runtime_denied_managed_file_names(principal) if principal is not None else []
        if principal is not None:
            params = replace(params, denied_resource_ids=denied_document_ids + denied_file_names)
        _kb_search_type = params.search_type or "default"

        _kb_llmobs_handle = start_llmobs_span(
            "retrieval",
            name=f"kb.search:{self.name or 'unknown'}",
            ml_app=resolve_ml_app("agentflow"),
            input_data=query,
            tags={
                "kb.name": self.name or "unknown",
                "search_type": _kb_search_type,
            },
        )

        try:
            with start_span(
                "kb.search",
                resource=self.name or "unknown",
                tags={"search_type": _kb_search_type, "kb.name": self.name or "unknown"},
            ) as _kb_span:
                # Apply KB-level defaults for title_alpha and field_alphas if not set
                if params.title_alpha is None and self.default_title_alpha is not None:
                    params.title_alpha = self.default_title_alpha
                if params.field_alphas is None and self.default_field_alphas:
                    params.field_alphas = self.default_field_alphas

                orchestrator = SearchOrchestrator(self)
                response = await orchestrator.search(params)
                final_documents = response.results
                if principal is not None:
                    final_documents = [
                        doc
                        for doc in final_documents
                        if runtime_managed_file_is_enabled(
                            principal,
                            kb_id=str(self.id),
                            document_id=str(
                                doc.metadata.get("document_id") or doc.metadata.get("source_file") or doc.id
                            ),
                            resource_name=str(
                                doc.metadata.get("filename")
                                or doc.metadata.get("source_file")
                                or doc.metadata.get("document_id")
                                or doc.id
                            ),
                        )
                    ]

                search_type = cast(SearchType, params.search_type).value
                if params.enable_mmr and search_type == "semantic" and final_documents:
                    # Reuse the embedding from the search executor instead of re-embedding
                    query_embedding = response.query_embedding or await self.embedder.embed_query(query)
                    if not query_embedding:
                        raise SearchError(
                            message="MMR reranking requires a non-empty query embedding",
                            query=query,
                            search_type="semantic",
                            kb_name=self.name,
                            retryable=False,
                        )
                    try:
                        await self._attach_stored_embeddings(final_documents)
                        document_score_tuples = []
                        for doc in final_documents:
                            score = doc.metadata.get("score")
                            if score is None:
                                raise ValueError(f"Document missing 'score' in metadata. Doc ID: {doc.id}")
                            document_score_tuples.append((doc, score))

                        mmr_results = await apply_maximal_marginal_relevance(
                            document_score_tuples,
                            query_embedding,
                            top_k=params.top_k,
                            lambda_param=params.mmr_lambda,
                            embedder=self.embedder,
                        )
                        final_documents = [doc for doc, _ in mmr_results]
                    except Exception as e:  # noqa: BLE001
                        raise SearchError(
                            message=f"MMR reranking failed: {e}",
                            query=query,
                            search_type="semantic",
                            kb_name=self.name,
                            retryable=False,
                        ) from e

                final_documents = final_documents[:requested_top_k]

                # Final stage: attach surrounding chunks to the surviving top
                # results only, AFTER fusion/rerank/MMR, so neighbors never
                # influence ranking. The returned list can exceed top_k by the
                # attached neighbors.
                if params.enable_surrounding_chunks and params.neighboring_chunks_count > 0 and final_documents:
                    from framework.knowledge.mixins.context_expansion import expand_final_results

                    try:
                        final_documents = await expand_final_results(
                            final_documents,
                            params.neighboring_chunks_count,
                            self.vector_db,
                        )
                    except Exception as e:  # noqa: BLE001
                        raise SearchError(
                            message=f"Neighboring chunk expansion failed: {e}",
                            query=query,
                            search_type=search_type,
                            kb_name=self.name,
                            retryable=False,
                        ) from e
                for doc in final_documents:
                    doc.metadata.pop("embedding", None)

                _kb_search_duration = time.perf_counter() - _kb_search_start
                try:
                    _kb_span.set_tag("kb.results_count", len(final_documents))
                    _kb_span.set_metric("kb.search_duration_seconds", _kb_search_duration)
                except Exception:  # noqa: BLE001 — observability tagging, non-critical
                    pass
                try:
                    _kb_m = MetricsClient.get()
                    _kb_tags = [f"kb:{self.name}"]
                    _kb_m.histogram("kb.search_duration_seconds", _kb_search_duration, tags=_kb_tags)
                    _kb_m.histogram("kb.results_count", float(len(final_documents)), tags=_kb_tags)
                except Exception:  # noqa: BLE001 — observability metrics, non-critical
                    pass

            # Annotate and close the LLMObs retrieval span
            if _kb_llmobs_handle is not None:
                with contextlib.suppress(ValueError, TypeError, RuntimeError):
                    annotate_llmobs_span(
                        span=_kb_llmobs_handle.span,
                        output_data=[
                            {
                                "id": getattr(doc, "id", None),
                                "name": getattr(doc, "name", None)
                                or (doc.metadata.get("title") if doc.metadata else None),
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
            return final_documents
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — keep search errors visible after recording telemetry
            if _kb_llmobs_handle is not None:
                mark_llmobs_span_error(
                    span=_kb_llmobs_handle.span,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
            raise
        finally:
            if _kb_llmobs_handle is not None:
                with contextlib.suppress(Exception):
                    _kb_llmobs_handle.close()

    def to_dict(self) -> dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display.

        Mirrors the full set persisted by ``build_kb_config_dict`` (minus
        ``tenant``, which is infrastructure scoped) so admins editing a KB
        through the API or UI see every setting that was configured. The
        derived ``capabilities`` block is for LLM discovery convenience.
        """
        multi_backend_supported = False
        if hasattr(self, "_vector_db") and self._vector_db:
            vector_db = self.vector_db
            multi_backend_supported = isinstance(vector_db, PGVectorDB)

        multi_vector_effective = bool(self.multi_vector_fields and multi_backend_supported)
        website_cfg = self.source_config.get("website") or {}
        processing_status = get_processing_status(self.source_config)
        processing_error = website_cfg.get("processing_error")
        searchable_index_fingerprint = website_cfg.get("searchable_index_fingerprint")
        searchable_index_version = website_cfg.get("searchable_index_version")
        requires_refresh = bool(website_cfg.get("needs_refresh")) if self.source_type == "website" else False
        refresh_required_settings = list(website_cfg.get("refresh_required_settings") or [])
        enrichment_schema = (
            self.enrichment_schema.model_dump()
            if self.enrichment_schema and hasattr(self.enrichment_schema, "model_dump")
            else self.enrichment_schema
        )
        return {
            "name": self.name,
            "description": self.description,
            "available": self.available,
            "tags": self.tags,
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            "animation_type": self.animation_type,
            "source_type": self.source_type,
            "source_paths": self.source_paths if self.source_type in {"url", "website"} else [],
            "files_without_readable_content": [Path(path).name for path in sorted(self._chunkless_source_paths)],
            "vector_db_type": self.vector_db_type,
            "chunk_size": self.chunk_size,
            "overlap_percentage": self.overlap_percentage,
            "chunking_strategy": self.chunking_strategy,
            "embedding_model": self.embedding_model,
            "enrichment_schema": enrichment_schema,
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
            "source_config": self.source_config,
            "processing_status": processing_status,
            "processing_error": processing_error,
            "requires_refresh": requires_refresh,
            "refresh_required_settings": refresh_required_settings,
            "requires_reindex": bool(self.source_config.get("needs_reindex")),
            "searchable_index_fingerprint": searchable_index_fingerprint,
            "searchable_index_version": searchable_index_version,
            "enrichment_completed_at": (
                self.enrichment_completed_at.isoformat() if self.enrichment_completed_at else None
            ),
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
        }

    def __str__(self) -> str:
        """String representation of the knowledge base."""
        return f"KnowledgeBase(name='{self.name}', chunk_size={self.chunk_size})"

    def __repr__(self) -> str:
        """Detailed string representation."""
        return f"KnowledgeBase(name='{self.name}', description='{self.description}', group='{self.group}')"

    async def get_stats(self) -> dict[str, Any]:
        """Get comprehensive statistics for this knowledge base."""
        total_chunks = 0
        status = "not_initialized"

        # Both gates required: ``_vector_db`` may be lazily created by
        # ``build_or_load`` mid-rollback while ``_initialized`` stays
        # ``False``, so without the ``_initialized`` guard a failed
        # ``replace_files`` could leave us querying a partially-built
        # backend.
        if self._initialized and self._vector_db:
            total_chunks = await self._vector_db.document_count()
            status = "ready"

        return {
            "total_documents": total_chunks,
            "total_chunks": total_chunks,
            "status": status,
            "initialized": self._initialized,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    async def save_to_database(
        self,
        *,
        is_active: bool | None = None,
        creation_ownership: CreationWorkerOwnership | None = None,
        processing_status: str | None = None,
        session: AsyncSession | None = None,
    ) -> str:
        """Save KB to PostgreSQL, in ``session``'s transaction when given (the caller commits)."""
        config = build_kb_config_dict(self)

        # Dynamic bucket name using tenant
        if not self._tenant:
            raise ValueError("KnowledgeBase requires tenant for S3 bucket")
        s3_bucket = get_tenant_s3_bucket_name(self._tenant)
        s3_prefix = f"knowledge_bases/{self._id}/"

        async def write(session: AsyncSession) -> None:
            await validate_knowledge_base_owner_in_session(session, self.owner_scope)
            if creation_ownership is not None:
                from framework.knowledge.creation_ownership import lock_creation_worker_in_session

                if is_active is not False:
                    raise ValueError("Creation workers may only save unpublished knowledge bases")
                await lock_creation_worker_in_session(session, creation_ownership, kb_id=uuid.UUID(self._id))
            result = await session.execute(
                sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == self._id).with_for_update()
            )
            existing = result.scalar_one_or_none()

            if existing:
                if creation_ownership is not None and (
                    existing.is_active is True or existing.source_index_empty is True
                ):
                    from framework.knowledge.creation_ownership import CreationConflictError

                    raise CreationConflictError("Creation cannot rewrite a published knowledge base")
                persisted_owner_scope = owner_scope_from_columns(
                    getattr(existing, "owner_provider", None),
                    getattr(existing, "owner_scope_type", None),
                    getattr(existing, "owner_scope_id", None),
                )
                if persisted_owner_scope != self.owner_scope:
                    raise ValueError("Knowledge-base owner scope is immutable")
                # File creation only ensures the initial row exists. Resuming
                # its exact source checkpoints must preserve the prepared
                # fingerprint already pinned by source admission.
                if creation_ownership is None or self.source_type in {"url", "website"}:
                    existing.name = self.name
                    existing.is_public = self.is_public
                    existing.created_by_user_id = self.created_by_user_id or existing.created_by_user_id
                    existing.description = self.description
                    persisted_status = get_processing_status((existing.config or {}).get("source_config") or {})
                    config["source_config"] = with_processing_status(
                        config["source_config"],
                        processing_status if processing_status is not None else persisted_status,
                    )
                    existing.config = config
                    existing.s3_bucket = s3_bucket
                    existing.s3_prefix = s3_prefix
                    existing.extra_metadata = self.kb_metadata
                    if is_active is not None:
                        existing.is_active = is_active
                        if is_active:
                            existing.source_index_empty = False
                # ``enrichment_completed_at`` is owned by ``mark_enrichment_completed``;
                # writing it here from ``self`` would clobber a fresh DB value with a
                # stale in-memory snapshot whenever a concurrent build_or_load races
                # an unrelated metadata save. The insert branch below still seeds it
                # because that row is brand new — no concurrent writer.
            else:
                if processing_status is not None:
                    config["source_config"] = with_processing_status(config["source_config"], processing_status)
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
                    enrichment_completed_at=self.enrichment_completed_at,
                    is_active=True if is_active is None else is_active,
                    owner_provider=self.owner_scope.provider if self.owner_scope is not None else None,
                    owner_scope_type=self.owner_scope.scope_type if self.owner_scope is not None else None,
                    owner_scope_id=self.owner_scope.scope_id if self.owner_scope is not None else None,
                )
                session.add(kb_record)

        if session is None:
            db = await get_database()
            async with db.async_session_factory() as own_session:
                await write(own_session)
                await own_session.commit()
        else:
            await write(session)

        self._db_backed = True
        self.source_config = config["source_config"]
        self._s3_bucket = s3_bucket
        self._s3_prefix = s3_prefix

        return self._id

    @classmethod
    async def load_from_database(
        cls,
        kb_id: str,
        *,
        include_unavailable: bool = False,
        include_inactive: bool = False,
        eval_source: EvalEnvironmentKnowledgeSource | None = None,
        metadata_only: bool = False,
        include_empty: bool = False,
    ) -> KnowledgeBase | None:
        """Load KB from PostgreSQL by UUID.

        Runtime lookup excludes inactive indices. Management may include an
        explicitly published empty index; lifecycle recovery may include a
        provisional row without making it discoverable to either caller.
        """
        db = await get_database()
        if eval_source is None:
            from framework.evals.knowledge import knowledge_base_is_selected, resolve_knowledge_source

            if not knowledge_base_is_selected(kb_id):
                return None
            if not metadata_only:
                eval_source = await resolve_knowledge_source(kb_id)

        async with db.async_session_factory() as session:
            query = sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id)
            if not include_inactive:
                published = KnowledgeBaseModel.is_active.is_(True)
                if include_empty:
                    published = sa.or_(published, KnowledgeBaseModel.source_index_empty.is_(True))
                query = query.where(published)
            if not include_unavailable:
                query = query.where(KnowledgeBaseModel.available.is_(True))
            result = await session.execute(query)
            record = result.scalar_one_or_none()

            if not record:
                return None

            config = cast(dict[str, Any] | None, record.config)
            if not config:
                raise ValueError(f"KB {kb_id} has no config in database - corrupted record")

            kb = cls(
                name=record.name,
                description=record.description or "",
                source_paths=config.get("source_paths") or [],
                source_type=config["source_type"],
                is_public=record.is_public,
                created_by_user_id=record.created_by_user_id,
                tenant=config.get("tenant"),
                owner_scope=owner_scope_from_columns(
                    getattr(record, "owner_provider", None),
                    getattr(record, "owner_scope_type", None),
                    getattr(record, "owner_scope_id", None),
                ),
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
                embedding_model=config.get("embedding_model"),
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
                source_config=config.get("source_config") or {},
            )

            kb._id = str(record.id)
            chunkless_source_paths = config.get("chunkless_source_paths", [])
            if not isinstance(chunkless_source_paths, list) or any(
                not isinstance(path, str) or path not in kb.source_paths for path in chunkless_source_paths
            ):
                raise ValueError(f"KB {kb_id} has invalid chunkless source paths in database")
            kb._chunkless_source_paths = set(chunkless_source_paths)
            kb._eval_source = eval_source
            if eval_source is not None:
                from framework.evals.knowledge import knowledge_cache_namespace

                kb._eval_namespace = knowledge_cache_namespace()
                kb.source_paths = list(eval_source.source_paths)
            kb._db_backed = True
            kb._s3_bucket = record.s3_bucket
            kb._s3_prefix = record.s3_prefix
            kb.available = bool(record.available)
            kb.source_index_empty = bool(record.source_index_empty)
            created_at = cast(datetime | None, record.created_at)
            updated_at = cast(datetime | None, record.updated_at)
            if created_at is not None:
                kb.created_at = created_at
            if updated_at is not None:
                kb.updated_at = updated_at
            kb.enrichment_completed_at = getattr(record, "enrichment_completed_at", None)

            return kb

    @classmethod
    async def load_from_database_by_name(
        cls,
        name: str,
        *,
        include_unavailable: bool = False,
        owner_scope: ScopeRef | None = None,
        metadata_only: bool = False,
        include_empty: bool = False,
    ) -> KnowledgeBase | None:
        """Load KB from PostgreSQL by name within one owner boundary."""
        db = await get_database()

        async with db.async_session_factory() as session:
            query = sa.select(KnowledgeBaseModel).where(
                KnowledgeBaseModel.name == name,
            )
            published = KnowledgeBaseModel.is_active.is_(True)
            if include_empty:
                published = sa.or_(published, KnowledgeBaseModel.source_index_empty.is_(True))
            query = query.where(published)
            if owner_scope is None:
                query = query.where(
                    KnowledgeBaseModel.owner_provider.is_(None),
                    KnowledgeBaseModel.owner_scope_type.is_(None),
                    KnowledgeBaseModel.owner_scope_id.is_(None),
                )
            else:
                query = query.where(
                    KnowledgeBaseModel.owner_provider == owner_scope.provider,
                    KnowledgeBaseModel.owner_scope_type == owner_scope.scope_type,
                    KnowledgeBaseModel.owner_scope_id == owner_scope.scope_id,
                )
            if not include_unavailable:
                query = query.where(KnowledgeBaseModel.available.is_(True))
            result = await session.execute(query)
            record = result.scalar_one_or_none()

            if not record:
                return None

            # Delegate to load_from_database with the found ID
            return await cls.load_from_database(
                str(record.id),
                include_unavailable=include_unavailable,
                metadata_only=metadata_only,
                include_empty=include_empty,
            )

    async def list_documents(
        self,
        metadata_filters: dict[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "asc",
        include_content: bool = True,
        denied_resource_ids: list[str] | None = None,
    ) -> list[Document]:
        """List documents with optional metadata filtering."""
        if not self._initialized:
            await self.initialize()

        documents: list[Document] = []
        vdb = self.vector_db

        if hasattr(vdb, "_pool"):
            await vdb._ensure_pool()
            params: list[Any] = [self.id]
            where_parts = ["kb_id = $1"]
            if denied_resource_ids:
                params.append(sorted(set(denied_resource_ids)))
                denied_param = f"${len(params)}::text[]"
                where_parts.append(vdb.managed_file_read_predicate(denied_param))
            if metadata_filters:
                filters_sql, filter_params = vdb._compile_filters(metadata_filters, start_param=len(params) + 1)
                if filters_sql:
                    where_parts.append(filters_sql)
                    params.extend(filter_params)

            sort_direction = sort_order.lower()
            if sort_direction not in {"asc", "desc"}:
                raise ValueError("sort_order must be 'asc' or 'desc'")
            if sort_by:
                _, sort_expression, _ = metadata_field_sql(sort_by, params)
                order_clause = f"ORDER BY {sort_expression} {sort_direction.upper()}, id ASC"
            else:
                order_clause = "ORDER BY id ASC"

            limit_clause = ""
            if limit is not None:
                if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                    raise ValueError("limit must be a non-negative integer")
                params.append(limit)
                limit_clause = f" LIMIT ${len(params)}"
            offset_clause = ""
            if offset:
                if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                    raise ValueError("offset must be a non-negative integer")
                params.append(offset)
                offset_clause = f" OFFSET ${len(params)}"

            async with vdb._pool.acquire() as conn:
                selected_columns = "id, chunk_metadata, document_id, chunk_index, source_file, s3_key"
                if include_content:
                    selected_columns += ", content"
                rows = await conn.fetch(
                    f"SELECT {selected_columns} FROM {vdb.table_name} "
                    f"WHERE {' AND '.join(where_parts)} {order_clause}{limit_clause}{offset_clause}",
                    *params,
                )
                for row in rows:
                    metadata = vdb._parse_row_metadata(row)
                    content = row["content"] if include_content else ""
                    documents.append(Document(id=row["id"], content=content, metadata=metadata))

        return documents

    @property
    def is_public(self) -> bool:
        """Check if this KB is public."""
        return self._is_public

    @property
    def created_by_user_id(self) -> str | None:
        """Get user ID that created this KB."""
        return self._created_by_user_id
