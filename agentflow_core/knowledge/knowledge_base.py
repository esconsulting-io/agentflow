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
    await kb.build_or_load()

Search runs through ``framework.knowledge.multi_kb_search.search_knowledge_bases``.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import hashlib
import inspect
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast, overload
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.domain_errors import SourceGenerationConflict

# Import knowledge base components
from agentflow_core.knowledge.base import (
    BaseKnowledgeSource,
    Document,
    SourceDocumentUnavailableError,
)
from agentflow_core.knowledge.chunking import ChunkingStrategy, resolve_chunking_config
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.enrichment.models import EnrichmentSchema
from agentflow_core.knowledge.index_state import publish_rebuilt_index_state
from agentflow_core.knowledge.kb_config import (
    REMOVED_SOURCE_TYPES,
    KnowledgeBaseSettings,
    KnowledgeBaseSourceType,
    RemovedKnowledgeSourceTypeError,
    TextSearchConfiguration,
    VectorField,
    parse_stored_config,
)
from agentflow_core.knowledge.kb_persistence import (
    ConfigPath,
    build_kb_cache_fingerprint,
    build_kb_config_dict,
    kb_cache_fingerprint,
    mark_enrichment_completed,
    source_kb_metadata,
    update_knowledge_base_row,
)
from agentflow_core.knowledge.processing_status import with_processing_status
from agentflow_core.knowledge.processors.contextual_processor import ContextualChunkProcessor, ContextualConfig
import agentflow_core.knowledge.rerankers.litellm_reranker as litellm_reranker
from agentflow_core.knowledge.source_files import (
    SourceFileRecord,
    SourceProcessingFailure,
    SourceVersion,
    document_id_for_source_identity,
    fail_source_processing,
    verify_local_source_file,
)
from agentflow_core.knowledge.source_text import persist_source_text
from agentflow_core.knowledge.sources.file import FileKnowledgeSource

# Import all source types
from agentflow_core.knowledge.sources.website import WebsiteKnowledgeSource
from agentflow_core.knowledge.vectordb.pgvector_db import DocumentChunkBatch, PGVectorDB
from agentflow_core.knowledge_errors import IndexingError, SearchError
from agentflow_core.llm.embedding_dimensions import EMBEDDING_STORAGE_DIMENSION
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model, validate_tenant_embedding_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import owner_scope_from_columns, validate_knowledge_base_owner_in_session
from agentflow_core.security.redaction import exception_log_data, redact_value
from agentflow_core.storage.source_keys import validate_kb_source_object_key
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.file_digest import file_sha256

if TYPE_CHECKING:
    from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.knowledge.chunking import ChunkingOverrides
from agentflow_core.knowledge.sources.image_text import file_image_text_config
from agentflow_core.storage.s3_service import get_s3_service, get_tenant_s3_bucket_name

logger = get_logger()

_T = TypeVar("_T")


class _SharedEmbedders:
    """Embedders shared across KnowledgeBase instances, by (tenant, model, dimensions)."""

    __slots__ = ("by_key",)

    def __init__(self) -> None:
        self.by_key: dict[tuple[str, str, int], LiteLLMEmbedder] = {}


_embedders = _SharedEmbedders()


def clear_shared_embedders_for_testing() -> None:
    """Forget every shared embedder, as a fresh worker process starts with none prepared."""
    _embedders.by_key.clear()


# Re-sends of one failed provider batch during a build; a blip never re-embeds the batches that succeeded.
_EMBEDDING_BATCH_RETRIES = 3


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


@dataclass(frozen=True, slots=True)
class _ChunkVectors:
    """Contextualized chunks with their content, title, and per-field embeddings, index-aligned."""

    chunks: list[Document]
    embeddings: list[list[float]]
    title_embeddings: list[list[float] | None] | None
    field_embeddings: dict[str, list[list[float] | None]]


class _Setting(Generic[_T]):
    """A ``KnowledgeBase`` attribute that reads and writes one field of its ``settings``."""

    def __set_name__(self, owner: type, name: str) -> None:
        self._field = name

    @overload
    def __get__(self, instance: None, owner: type) -> _Setting[_T]: ...

    @overload
    def __get__(self, instance: KnowledgeBase, owner: type) -> _T: ...

    def __get__(self, instance: KnowledgeBase | None, owner: type) -> _T | _Setting[_T]:
        if instance is None:
            return self
        return cast(_T, getattr(instance.settings, self._field))

    def __set__(self, instance: KnowledgeBase, value: _T) -> None:
        setattr(instance.settings, self._field, value)


def _stamp_source_identity(
    chunks: list[Document], indexed_source_file: str, source_record: SourceFileRecord | None
) -> None:
    """Give every chunk its indexed source file and the admitted source's recorded file facts."""
    for chunk in chunks:
        chunk.metadata["source_file"] = indexed_source_file
        if source_record is not None:
            if source_record.original_filename is not None:
                chunk.metadata["original_filename"] = source_record.original_filename
            if source_record.size_bytes is not None:
                chunk.metadata["metadata_file_size"] = source_record.size_bytes
            if source_record.media_type is not None:
                chunk.metadata["media_type"] = source_record.media_type


class KnowledgeBase:
    """Universal knowledge base — document storage + retrieval + search.

    Constructed with its exact ``KnowledgeBaseSettings`` and the tenant whose database holds it. Each setting
    attribute below reads and writes that settings model, which validates every assignment.
    """

    source_type = _Setting[KnowledgeBaseSourceType]()
    source_paths = _Setting[list[str]]()
    chunk_size = _Setting[int | None]()
    overlap_percentage = _Setting[float]()
    chunking_strategy = _Setting[ChunkingStrategy | None]()
    embedding_model = _Setting[str]()
    tags = _Setting[list[str]]()
    group = _Setting[str]()
    icon = _Setting[str]()
    icon_variant = _Setting[str]()
    icon_color = _Setting[str]()
    animation_type = _Setting[str]()
    enrichment_schema = _Setting[EnrichmentSchema | None]()
    contextual_model = _Setting[str | None]()
    contextual_batch_size = _Setting[int]()
    context_max_chars = _Setting[int]()
    multi_vector_fields = _Setting[list[VectorField]]()
    default_title_alpha = _Setting[float]()
    default_field_alphas = _Setting[dict[VectorField, float]]()
    text_search_config = _Setting[TextSearchConfiguration]()
    reranker_model = _Setting[str | None]()
    reranker_top_n = _Setting[int]()
    source_config = _Setting[dict[str, Any]]()

    def __init__(
        self,
        name: str,
        description: str,
        *,
        tenant: str,
        settings: KnowledgeBaseSettings,
        is_public: bool = False,
        created_by_user_id: str | None = None,
        owner_scope: ScopeRef | None = None,
        kb_metadata: dict[str, Any] | None = None,
        kb_id: str | None = None,
    ):
        """Initialize the knowledge base.

        ``tenant`` is the tenant whose database stores this KB; it scopes source objects and model policy.
        ``kb_metadata`` is the row's ``extra_metadata``. ``kb_id`` is the canonical UUID of a KB that already has
        one (a loaded row or a creation job's reserved id); a new id is generated otherwise.
        """
        if not tenant:
            raise ValueError(f"Knowledge base '{name}' requires the tenant that stores it")
        if kb_id is not None and str(uuid.UUID(kb_id)) != kb_id:
            raise ValueError("Knowledge-base ID must be a canonical UUID")
        self._id = kb_id if kb_id is not None else str(uuid.uuid4())
        self.name = name
        self.description = description
        self.available = True
        self.settings = settings
        self.owner_scope = owner_scope

        # Ownership / Tenant properties
        self._is_public = is_public
        self._created_by_user_id = created_by_user_id
        self._tenant = tenant
        self.kb_metadata = dict(kb_metadata or {})

        # Runtime state
        self._source = None
        self._embedder = None
        # The stored index does not match the current settings or sources; searches fail until it is rebuilt.
        self._index_stale = False
        self._vector_db = None
        self._reranker = None
        self._contextual_processor = None
        self._initialized = False
        self._force_rebuild_after_failure = False
        self._last_build_chunk_count: int | None = None
        self._init_lock = asyncio.Lock()

        # Database-backed KB tracking
        self._db_backed = False
        # The processing fingerprint stored on the row when this instance was loaded or inserted. Long-running jobs
        # compare it with the row's current value to tell whether indexing settings changed while they ran.
        self.persisted_cache_fingerprint: str | None = None

        self.created_at = datetime.now(timezone.utc)
        self.updated_at = datetime.now(timezone.utc)
        self.enrichment_completed_at: datetime | None = None

    @property
    def _chunkless_source_paths(self) -> set[str]:
        """Configured paths the last completed build produced no chunks for.

        Excluded from the cache completeness expectation so one such path cannot force a rebuild on every
        subsequent ``build_or_load``.
        """
        return set(self.settings.chunkless_source_paths)

    @_chunkless_source_paths.setter
    def _chunkless_source_paths(self, paths: set[str]) -> None:
        self.settings.chunkless_source_paths = sorted(paths)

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

    async def _upload_local_source_object(self, file_path: Path) -> str | None:
        """Upload a persisted local source and return the authoritative S3 key."""
        if not self._db_backed:
            return None

        s3_key = await get_s3_service(self._tenant).upload_kb_file(
            kb_id=self.id,
            local_file_path=str(file_path),
            expected_kb_created_at=self.created_at,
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

        s3_key = await get_s3_service(self._tenant).upload_bytes(
            content.encode("utf-8"),
            "knowledge_bases",
            self.id,
            filename,
            metadata={"kb_id": self.id, "original_filename": filename},
            expected_kb_created_at=self.created_at,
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

        return ChunkingOverrides(
            chunk_size=self.chunk_size,
            overlap=self.overlap_percentage,
            strategy=self.chunking_strategy,
        )

    def _create_chunking_config(self) -> Any:
        """Apply KB overrides to the source type's canonical chunking defaults."""
        return resolve_chunking_config(self.source_type, self._chunking_overrides())

    async def _require_allowed_embedding_model(self) -> None:
        """Fail a search when the tenant's model policy no longer allows the KB's stored embedding model.

        The stored model is never replaced at read time: the index stays as embedded, and a rebuild adopts an
        allowed model (``adopt_tenant_embedding_model``).
        """
        try:
            await self.embedder.prepare_model(self._tenant)
        except TenantModelPolicyError as exc:
            raise SearchError(
                message=(
                    f"Knowledge base embedding model '{self.embedding_model}' is no longer allowed for this tenant. "
                    "Reindex this knowledge base before searching."
                ),
                kb_name=self.name,
                retryable=False,
            ) from exc

    async def adopt_tenant_embedding_model(self) -> None:
        """Before a rebuild, keep the stored embedding model while the tenant allows it, else store its default.

        A model the tenant's knowledge-base embedding policy rejects is replaced by the model the tenant waterfall
        resolves for the platform default, written as the KB's ``embedding_model`` with the processing fingerprint
        of the row's current settings, so the rebuild embeds and stamps its chunks with that model.
        """
        try:
            await validate_tenant_embedding_model(self._tenant, self.embedding_model)
            return
        except TenantModelPolicyError:
            resolved = (await resolve_tenant_model(self._tenant, DEFAULT_EMBEDDING_MODEL, allow_fallback=True)).model
        kb_metadata = self.kb_metadata

        def adopt(current: Mapping[str, Any]) -> dict[ConfigPath, object]:
            settings, _ = parse_stored_config(dict(current))
            settings.embedding_model = resolved
            return {("embedding_model",): resolved, ("cache_fingerprint",): kb_cache_fingerprint(settings, kb_metadata)}

        written = await update_knowledge_base_row(self._id, adopt, expected_updated_at=None)
        if written is None:
            raise ValueError(f"Knowledge base '{self._id}' was deleted before its embedding model was adopted")
        logger.info(
            f"KB '{self.name}' adopted embedding model '{resolved}' for its rebuild",
            event="knowledge_base_embedding_model_adopted",
            data={"kb_id": self._id, "previous_model": self.embedding_model, "embedding_model": resolved},
        )
        self.embedding_model = resolved
        self._embedder = None
        self.persisted_cache_fingerprint = written.config["cache_fingerprint"]

    async def _is_cache_valid(self, *, document_count: int | None = None) -> bool:
        """Check if KB already has data (no need to rebuild)."""
        count = await self.vector_db.document_count() if document_count is None else document_count
        if count <= 0:
            return False

        fingerprints = await self.vector_db.cache_fingerprints()
        expected = build_kb_cache_fingerprint(self)
        if fingerprints != {expected}:
            logger.info(
                f"KB '{self.name}' cache fingerprint mismatch; rebuilding index",
                data={"kb_id": self.id, "stored_fingerprints": sorted(fingerprints, key=str), "expected": expected},
            )
            return False

        cache_is_complete = await self._cache_covers_source_paths()
        if cache_is_complete:
            self._index_stale = False
        return cache_is_complete

    async def _cache_covers_source_paths(self) -> bool:
        """Validate source custody, or configured paths for explicitly untracked file KBs.

        A ``replace_files`` rebuild that failed mid-write and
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
        inventory_complete = await self.vector_db.source_inventory_is_complete()
        if inventory_complete is not None:
            return inventory_complete
        indexed_source_files = await self.vector_db.distinct_source_files()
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

    def _stamp_cache_fingerprint(self, documents: list[Document]) -> None:
        cache_fingerprint = build_kb_cache_fingerprint(self)
        for document in documents:
            if isinstance(document.metadata, dict):
                document.metadata["kb_cache_fingerprint"] = cache_fingerprint
                document.metadata.pop("kb_source_text", None)

    async def _persist_extracted_source_text(
        self,
        source: BaseKnowledgeSource,
        chunks: list[Document],
        *,
        source_file: str,
        document_id: str,
        original_key: str | None,
        file_hash: str,
    ) -> None:
        if not self._db_backed or not isinstance(source, FileKnowledgeSource):
            return
        document = source.get_source_document(source_file)
        if document.local_path is not None:
            return
        reference = await persist_source_text(
            tenant_id=self._tenant,
            kb_id=self.id,
            document_id=document_id,
            original_key=validate_kb_source_object_key(original_key, kb_id=self.id),
            original_sha256=file_hash,
            processing_fingerprint=build_kb_cache_fingerprint(self),
            content=document.content,
            expected_kb_created_at=self.created_at,
        )
        for chunk in chunks:
            chunk.metadata["kb_source_text"] = reference.model_dump()

    def _create_vector_db(self) -> PGVectorDB:
        """The pgvector store of this KB's chunks."""
        return PGVectorDB(
            kb_id=self._id,
            embedding_model=self.embedding_model,
            additional_vector_fields=list[str](self.multi_vector_fields),
        )

    def _file_extraction_kwargs(self) -> dict[str, Any]:

        config = file_image_text_config(self.source_config)
        return {
            "image_text": config,
            "tenant_id": self._tenant,
            "image_text_kb_id": self.id if config is not None else None,
            "kb_created_at": self.created_at if self._db_backed else None,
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
    def embedder(self) -> LiteLLMEmbedder:
        """Get the embedder, creating if needed."""
        if self._embedder is None:
            key = (self._tenant, self.embedding_model, EMBEDDING_STORAGE_DIMENSION)
            embedder = _embedders.by_key.get(key)
            if embedder is None:
                embedder = LiteLLMEmbedder(
                    model=self.embedding_model,
                    dimensions=EMBEDDING_STORAGE_DIMENSION,
                    batch_retries=_EMBEDDING_BATCH_RETRIES,
                )
                _embedders.by_key[key] = embedder
            self._embedder = embedder

        return self._embedder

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
    def contextual_processor(self) -> ContextualChunkProcessor | None:
        """Get the contextual processor, creating if needed."""
        if self._contextual_processor is None and self.contextual_model:
            self._contextual_processor = ContextualChunkProcessor(
                ContextualConfig(model=self.contextual_model, batch_size=self.contextual_batch_size)
            )
        return self._contextual_processor

    @property
    def id(self) -> str:
        """Get the unique ID of the knowledge base."""
        return self._id

    async def initialize(self) -> None:
        """Open the runtime of a persisted knowledge base.

        Initializes the embedder, resolves the embedding model, and connects the
        vector DB so the stored index can be searched. Source documents are
        indexed only by explicit ``build_or_load`` calls.
        """
        if self.source_type in REMOVED_SOURCE_TYPES:
            raise RemovedKnowledgeSourceTypeError(kb_name=self.name, source_type=self.source_type)
        async with self._init_lock:
            if self._initialized:
                return
            if not self._db_backed:
                raise RuntimeError(f"KnowledgeBase '{self.name}' must be persisted before it is initialized")

            # The stored chunks' fingerprints are compared with the current settings.
            self._vector_db = self._create_vector_db()
            count = await self.vector_db.document_count()
            if count > 0 and not await self._is_cache_valid(document_count=count):
                # A stale index cannot be served; searches fail closed until reindex.
                self._index_stale = True

            self._initialized = True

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
                logger.warning(
                    "Failed to close KB resource",
                    event="kb.close_failed",
                    data={"kb_name": self.name, **exception_log_data(e)},
                    exc_info=True,
                )

    async def build_or_load(
        self,
        *,
        force_rebuild: bool = False,
        allow_partial_website_crawl: bool = False,
        managed_sources: dict[str, SourceFileRecord] | None = None,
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
        if allow_partial_website_crawl and (self.source_type != "website" or not force_rebuild):
            raise ValueError("Partial website crawls require an explicit website rebuild")
        if job_ownership is not None and (managed_sources is None or not force_rebuild):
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
            source_records: dict[str, SourceFileRecord] = {}
            source_hashes: dict[str, str] = {}
            if managed_sources is not None:
                source_records, source_hashes = self._claim_managed_sources(managed_sources)
            if (
                managed_sources is None
                and not force_rebuild
                and not self._force_rebuild_after_failure
                and await self._is_cache_valid()
            ):
                return set()

            self._source = self._build_source(
                managed_sources, strict_extraction=job_ownership is not None and not initial_build
            )
            self._vector_db = self._create_vector_db()

            docs_to_embed: list[Document] = []
            source_loader = self.source.load()
            async for doc in source_loader:  # pyright: ignore[reportGeneralTypeIssues]
                docs_to_embed.append(doc)

            if (
                job_ownership is not None
                and not initial_build
                and cast(FileKnowledgeSource, self._source).extraction_errors
            ):
                raise ValueError("Some files could not be read; the existing index was preserved")

            crawl_errors = getattr(self._source, "crawl_errors", [])
            crawl_error_count = len(crawl_errors)
            if not await self._accept_website_crawl(crawl_error_count, allow_partial_website_crawl):
                return set()

            document_batches: list[DocumentChunkBatch] = []
            if docs_to_embed:
                document_batches = await self._index_documents(
                    docs_to_embed,
                    source_records=source_records,
                    source_hashes=source_hashes,
                    force_rebuild=force_rebuild,
                    managed=managed_sources is not None,
                    crawl_error_count=crawl_error_count,
                )
            indexed_document_ids = {batch.document_id for batch in document_batches}

            built_source_files = {
                source_file
                for doc in docs_to_embed
                if isinstance(doc.metadata, dict) and (source_file := doc.metadata.get("source_file"))
            }
            if managed_sources is not None:
                await self._publish_managed_sources(
                    managed_sources,
                    source_records=source_records,
                    source_hashes=source_hashes,
                    document_batches=document_batches,
                    built_source_files=built_source_files,
                    job_ownership=job_ownership,
                    initial_build=initial_build,
                    loaded=bool(docs_to_embed),
                )
            else:
                self._chunkless_source_paths = {
                    path for path in self.source_paths if not _source_path_is_represented(path, built_source_files)
                }
            await self._finish_build(
                enriched=bool(docs_to_embed),
                indexed_document_ids=indexed_document_ids,
                crawl_errors=crawl_errors,
            )
            return indexed_document_ids
        except Exception:
            # A partial build leaves ``_vector_db`` referencing a half-populated
            # index; reset state and force the next caller past the cache gate
            # so it does a clean rebuild rather than accepting stale chunks.
            # Re-raise so the failure surfaces to the caller instead of
            # silently leaving a broken KB.
            self._vector_db = None
            self._force_rebuild_after_failure = True
            raise

    def _claim_managed_sources(
        self, managed_sources: dict[str, SourceFileRecord]
    ) -> tuple[dict[str, SourceFileRecord], dict[str, str]]:
        """Check that each managed file is claimed for these settings; return its record and verified hash by name."""
        if not managed_sources or self.source_type in {"url", "website"}:
            raise ValueError("Managed file processing requires a non-empty file source snapshot")
        fingerprint = build_kb_cache_fingerprint(self)
        source_records: dict[str, SourceFileRecord] = {}
        source_hashes: dict[str, str] = {}
        for local_path, record in managed_sources.items():
            if (
                str(record.kb_id) != self.id
                or record.state != "processing"
                or record.processing_fingerprint != fingerprint
                or record.source_file in source_records
            ):
                raise SourceGenerationConflict("Managed files must be uniquely claimed for these processing settings")
            source_records[record.source_file] = record
            source_hashes[record.source_file] = verify_local_source_file(local_path, record)
        return source_records, source_hashes

    def _build_source(
        self, managed_sources: dict[str, SourceFileRecord] | None, *, strict_extraction: bool
    ) -> BaseKnowledgeSource:
        """Return the source to load: the managed file snapshot, or the configured source."""
        if managed_sources is None:
            return self._create_source()
        return FileKnowledgeSource(
            paths=list(managed_sources),
            file_sources=managed_sources,
            chunking_overrides=self._chunking_overrides(),
            # A strict reindex rejects any unreadable file; an initial build keeps the readable ones.
            fail_on_extraction_error=strict_extraction,
            **self._file_extraction_kwargs(),
            **self._enrichment_source_kwargs(),
        )

    async def _accept_website_crawl(self, crawl_error_count: int, allow_partial_website_crawl: bool) -> bool:
        """Whether a website crawl with errors may still be indexed; refuse a partial crawl over changed settings."""
        if self.source_type != "website" or not crawl_error_count:
            return True
        if not allow_partial_website_crawl:
            logger.warning(
                f"Website-source rebuild for KB '{self.name}' aborted after crawl errors; "
                "preserving the existing index",
                event="kb.website_rebuild.aborted",
                data={"kb_id": self.id, "crawl_errors": crawl_error_count},
            )
            return False
        fingerprints = await self.vector_db.cache_fingerprints()
        if fingerprints and fingerprints != {build_kb_cache_fingerprint(self)}:
            raise ValueError("Partial website crawl cannot replace changed indexing settings; existing index preserved")
        return True

    async def _index_documents(
        self,
        docs_to_embed: list[Document],
        *,
        source_records: dict[str, SourceFileRecord],
        source_hashes: dict[str, str],
        force_rebuild: bool,
        managed: bool,
        crawl_error_count: int,
    ) -> list[DocumentChunkBatch]:
        """Embed loaded documents, build one batch per source document and publish the unmanaged ones."""
        if not self._db_backed:
            raise RuntimeError(f"KnowledgeBase '{self.id}' must be persisted before source documents can be indexed")
        source = self.source
        vectors = await self._embed_chunks(
            docs_to_embed, lambda source_file: source.get_source_document(source_file).content
        )
        final_docs = vectors.chunks

        doc_groups = defaultdict(list)
        for i, doc in enumerate(final_docs):
            src_file = (
                doc.metadata.get("source_file")
                or doc.metadata.get("filename")
                or (doc.id.rsplit("_", 1)[0] if "_" in doc.id else "unknown")
            )
            doc_groups[src_file].append((i, doc))

        document_batches = [
            await self._document_batch(
                source_file, doc_indices, vectors, source_records=source_records, source_hashes=source_hashes
            )
            for source_file, doc_indices in doc_groups.items()
        ]

        if self.source_type == "website" and force_rebuild:
            # An incomplete crawl cannot establish that an unseen page was removed.
            # Publish successful pages together while retaining all unseen evidence.
            publish = (
                self.vector_db.add_document_chunk_batches
                if crawl_error_count
                else self.vector_db.replace_all_document_chunks
            )
            await publish(document_batches)
        elif not managed:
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
                )
        self._last_build_chunk_count = (
            await self.vector_db.document_count()
            if self.source_type == "website" and crawl_error_count
            else len(final_docs)
        )
        return document_batches

    async def _document_batch(
        self,
        source_file: str,
        doc_indices: list[tuple[int, Document]],
        vectors: _ChunkVectors,
        *,
        source_records: dict[str, SourceFileRecord],
        source_hashes: dict[str, str],
    ) -> DocumentChunkBatch:
        """Resolve one source document's hash and stored object, persist its text and return its chunk batch."""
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

        effective_source_file = cast(str, doc_chunks[0].metadata.get("source_file") if doc_chunks else source_file)
        source_path = self._local_source_path_for(effective_source_file)

        file_hash = None
        extracted_source_content: str | None = None
        if self.source_type in {"url", "website"}:
            extracted_source_content = self.source.get_source_document(effective_source_file).content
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
            with contextlib.suppress(OSError):
                file_hash = await asyncio.to_thread(file_sha256, str(source_path))

        if not file_hash:
            raise SourceDocumentUnavailableError(
                f"knowledge source did not publish an exact source document for '{effective_source_file}'"
            )

        document_id = (
            source_record.document_id
            if source_record is not None
            else document_id_for_source_identity(effective_source_file)
        )
        s3_key = await self._source_object_key(
            effective_source_file,
            document_id=document_id,
            source_record=source_record,
            source_path=source_path,
            extracted_source_content=extracted_source_content,
        )

        self._stamp_cache_fingerprint(doc_chunks)
        await self._persist_extracted_source_text(
            self.source,
            doc_chunks,
            source_file=effective_source_file,
            document_id=document_id,
            original_key=s3_key,
            file_hash=file_hash,
        )

        return DocumentChunkBatch(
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

    async def _source_object_key(
        self,
        source_file: str,
        *,
        document_id: str,
        source_record: SourceFileRecord | None,
        source_path: Path | None,
        extracted_source_content: str | None,
    ) -> str:
        """Return the stored object key for a source document, uploading it when no managed record holds one."""
        s3_key: str | None = None
        if source_record is not None:
            s3_key = source_record.object_key
        elif self.source_type in {"url", "website"}:
            if extracted_source_content is None:
                raise SourceDocumentUnavailableError(
                    f"knowledge source did not publish an extracted document for '{source_file}'"
                )
            s3_key = await self._upload_source_bytes(
                extracted_source_content,
                filename=f"{document_id}.txt",
                content_type="text/plain",
            )
        elif source_path is not None:
            s3_key = await self._upload_local_source_object(source_path)

        if not s3_key:
            raise RuntimeError(f"KnowledgeBase '{self.id}' could not persist source object for '{source_file}'")
        return s3_key

    async def _publish_managed_sources(
        self,
        managed_sources: dict[str, SourceFileRecord],
        *,
        source_records: dict[str, SourceFileRecord],
        source_hashes: dict[str, str],
        document_batches: list[DocumentChunkBatch],
        built_source_files: set[str],
        job_ownership: BatchJobOwnership | None,
        initial_build: bool,
        loaded: bool,
    ) -> None:
        """Publish a managed snapshot: built batches, chunkless files and the files that could not be read."""
        for local_path, record in managed_sources.items():
            if verify_local_source_file(local_path, record) != source_hashes[record.source_file]:
                raise SourceGenerationConflict("Retained source changed while its chunks were processed")
        extraction_errors = cast(FileKnowledgeSource, self._source).extraction_errors
        if not loaded:
            self._last_build_chunk_count = 0
        document_batches = [
            *document_batches,
            *(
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
            ),
        ]
        if document_batches:
            if job_ownership is not None and not initial_build:
                await self.vector_db.replace_all_document_chunks(
                    document_batches,
                    job_ownership=job_ownership,
                    publish_index_state=partial(
                        publish_rebuilt_index_state,
                        kb_id=self.id,
                        source_files=[batch.source_file for batch in document_batches],
                        chunkless_source_files=[batch.source_file for batch in document_batches if not batch.chunks],
                        built_cache_fingerprint=self.persisted_cache_fingerprint,
                    ),
                )
            else:
                await self.vector_db.add_document_chunk_batches(document_batches, job_ownership=job_ownership)
        await fail_source_processing(
            kb_id=uuid.UUID(self.id),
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

    async def _finish_build(self, *, enriched: bool, indexed_document_ids: set[str], crawl_errors: list[Any]) -> None:
        """Record enrichment completion, clear the rebuild flags and keep website crawl warnings."""
        if enriched and self.enrichment_schema is not None:
            self.enrichment_completed_at = datetime.now(timezone.utc)
            if self._db_backed:
                try:
                    await mark_enrichment_completed(self._id, self.enrichment_completed_at)
                except (SQLAlchemyError, RuntimeError) as e:
                    logger.warning(
                        "Failed to persist enrichment completion timestamp",
                        event="kb.enrichment.timestamp_persist_failed",
                        data={"kb_id": self._id, **exception_log_data(e)},
                    )
        self._force_rebuild_after_failure = False
        self._index_stale = False
        crawl_error_count = len(crawl_errors)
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

    async def replace_files(self, replacement_paths: list[str]) -> None:
        await self._rebuild_with_source_paths(list(replacement_paths or []))

    async def _rebuild_with_source_paths(self, new_source_paths: list[str]) -> None:
        """Force-rebuild against ``new_source_paths``, then drop orphans and persist.

        A failed rebuild restores the previous in-memory source state and
        re-raises, so neither the vector DB cleanup nor the source-path write
        can run against a claim the index does not back. A rebuild that
        indexes nothing while source paths remain is treated the same way:
        the local scan found no source bytes (vanished upload staging,
        S3-key source paths), and letting it proceed would orphan-clean
        every remaining document and its S3 source object.
        """
        pre_existing = await self._snapshot_existing_documents()
        previous_source_paths = list(self.source_paths)
        previous_source = self._source
        self.source_paths = new_source_paths
        self._source = self._create_source() if self.source_paths else None
        try:
            indexed = await self.build_or_load(force_rebuild=True)
            if self.source_paths and not indexed:
                raise ValueError("source rebuild produced no searchable documents")
            await self._cleanup_orphans_against_indexed(pre_existing, indexed)
            if self._db_backed:
                await self._write_source_paths()
        except Exception:
            self.source_paths = previous_source_paths
            self._source = previous_source
            raise

    async def _snapshot_existing_documents(self) -> list[dict[str, Any]]:
        """Capture full doc info (incl. document_id + s3_key) before a rebuild.

        Pairs with ``_cleanup_orphans_against_indexed`` to drop documents that
        ``build_or_load`` did not re-index. Using ``build_or_load``'s return
        value as the "should still exist" set handles indirection that
        path→document_id derivation can't — e.g. zip-extracted docs whose
        ``document_id`` is the extracted filename, not the zip basename.
        """
        return list(await self.vector_db.list_documents())

    async def _cleanup_orphans_against_indexed(
        self,
        pre_existing: list[dict[str, Any]],
        indexed_doc_ids: set[str],
    ) -> None:
        """Drop pre-rebuild docs that ``build_or_load`` did not re-index."""
        if not pre_existing:
            return
        orphans = [doc for doc in pre_existing if doc.get("document_id") and doc["document_id"] not in indexed_doc_ids]
        await self._cleanup_orphan_documents(orphans)

    async def _cleanup_orphan_documents(self, orphans: list[dict[str, Any]]) -> None:
        """Delete chunks and atomically retain exact object cleanup for orphaned documents."""
        if not orphans:
            return

        document_ids = [doc["document_id"] for doc in orphans if doc.get("document_id")]
        await self.vector_db.delete_document_chunks_many(document_ids)

        # Exact object cleanup was queued atomically with the chunk deletion.
        # The durable receipt survives SDK failures, cancellation and process loss.

    def _claimed_source_skip(
        self, source_record: SourceFileRecord, *, s3_key: str, source_file: str | None
    ) -> dict[str, Any] | None:
        """Check a claimed source against this KB; the skip result when it is already indexed or empty."""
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
        return None

    async def _publish_empty_source(
        self,
        source_version: SourceVersion | None,
        *,
        document_id: str,
        s3_key: str,
        source_file: str,
        file_hash: str,
        job_ownership: BatchJobOwnership | None,
    ) -> dict[str, Any]:
        """Record a file that extracted to zero chunks and return its ``skipped_empty`` result."""
        if source_version is not None:
            await self.vector_db.publish_empty_source(
                version=source_version,
                s3_key=s3_key,
                source_file=source_file,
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

    async def process_file_incrementally(
        self,
        s3_key: str,
        force_reprocess: bool = False,
        source_file: str | None = None,
        source_record: SourceFileRecord | None = None,
        job_ownership: BatchJobOwnership | None = None,
    ) -> dict[str, Any]:
        """Process a single file incrementally with change detection."""
        if source_record is not None:
            claimed_skip = self._claimed_source_skip(source_record, s3_key=s3_key, source_file=source_file)
            if claimed_skip is not None:
                return claimed_skip
        s3_service = get_s3_service(self._tenant)
        document_id = source_record.document_id if source_record else document_id_for_source_identity(s3_key)
        indexed_source_file = source_record.source_file if source_record else (source_file or s3_key)
        source_version = (
            SourceVersion(document_id=document_id, generation=source_record.generation) if source_record else None
        )

        local_path = await s3_service.download_kb_file(s3_key)

        try:
            if source_record is not None:
                file_hash = await asyncio.to_thread(verify_local_source_file, local_path, source_record)
            else:
                file_hash = hashlib.sha256(await asyncio.to_thread(Path(local_path).read_bytes)).hexdigest()

            if not force_reprocess and source_record is None:
                existing_info = await self.vector_db.get_document_info(document_id)

                if existing_info and existing_info.get("file_hash") == file_hash:
                    os.remove(local_path)
                    return {
                        "status": "skipped",
                        "document_id": document_id,
                        "file_hash": file_hash,
                        "chunk_count": existing_info.get("chunk_count"),
                        "reason": "file unchanged (hash match)",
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
                return await self._publish_empty_source(
                    source_version,
                    document_id=document_id,
                    s3_key=s3_key,
                    source_file=indexed_source_file,
                    file_hash=file_hash,
                    job_ownership=job_ownership,
                )

            _stamp_source_identity(chunks, indexed_source_file, source_record)

            # Every chunk here carries ``indexed_source_file``. The loader keyed its document by the admitted source
            # identity, or by the downloaded path for files processed without an admitted source record.
            loader_source_file = indexed_source_file if source_record is not None else str(local_path)
            vectors = await self._embed_chunks(
                chunks, lambda _source_file: source.get_source_document(loader_source_file).content
            )
            chunks = vectors.chunks

            existing = (
                source_record.published_generation is not None
                if source_record
                else await self.vector_db.get_document_info(document_id) is not None
            )
            status = "updated" if existing else "added"

            self._stamp_cache_fingerprint(chunks)

            await self._persist_extracted_source_text(
                source,
                chunks,
                source_file=loader_source_file,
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
            if Path(local_path).exists():  # noqa: ASYNC240  # ASYNC-1[cancellation-cleanup]: local_path cleanup in finally stays synchronous so a re-cancel cannot skip it
                os.remove(local_path)

    async def add_content(self, *, s3_key: str, force_reprocess: bool = False) -> dict[str, Any]:
        """Index one source object already stored in S3 under ``s3_key``."""
        if not self._initialized:
            await self.initialize()

        result = await self.process_file_incrementally(s3_key=s3_key, force_reprocess=force_reprocess)
        if result.get("status") != "error":
            if result["status"] == "skipped_empty":
                self._chunkless_source_paths = self._chunkless_source_paths | {s3_key}
            else:
                self._chunkless_source_paths = self._chunkless_source_paths - {s3_key}
            await self._remember_source_path(s3_key)
        return result

    async def _remember_source_path(self, source_path: str) -> None:
        if source_path not in self.source_paths:
            self.source_paths.append(source_path)
            self._source = None
        if self._db_backed:
            await self._write_source_paths()

    async def _embed_chunks(self, documents: list[Document], source_text: Callable[[str], str]) -> _ChunkVectors:
        """Contextualize chunks, then embed their content and every configured field vector.

        ``source_text`` returns the extracted document text for a chunk's ``source_file``.

        Every indexing path uses this, so a chunk gets the same vectors however
        its file arrived. Chunk contents plus every non-empty optional field
        value go into ONE embed_documents call so tenant budget/RPM capacity is
        reserved once per logical request (mirroring the chat path); the
        embedder batches internally.
        """
        await self._apply_contextual_retrieval(documents, source_text)
        contents = [doc.content.replace("\x00", "\ufffd") for doc in documents]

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
            if "title" in requested_fields:
                titles = [d.metadata.get("document_title") or d.metadata.get("section_title") or "" for d in documents]
                _queue_optional_values("title", titles)

            for field in self.multi_vector_fields:
                if field == "title":
                    continue
                _queue_optional_values(field, [d.metadata.get(field, "") for d in documents])

        # The embedder retries each provider batch on typed transient errors,
        # so a blip re-sends one batch instead of the whole build.
        all_embeddings = await self.embedder.embed_documents(texts_to_embed)
        if len(all_embeddings) != len(texts_to_embed):
            raise RuntimeError(
                f"Embedding provider returned {len(all_embeddings)} vectors for {len(texts_to_embed)} texts"
            )

        title_embeddings: list[list[float] | None] | None = None
        field_embeddings: dict[str, list[list[float] | None]] = {}
        for field_key, positions in optional_field_positions.items():
            values: list[list[float] | None] = [None] * len(documents)
            for value_index, text_index in positions:
                values[value_index] = all_embeddings[text_index]
            if field_key == "title":
                title_embeddings = values
            else:
                field_embeddings[field_key] = values
        return _ChunkVectors(
            chunks=documents,
            embeddings=all_embeddings[: len(contents)],
            title_embeddings=title_embeddings,
            field_embeddings=field_embeddings,
        )

    async def _apply_contextual_retrieval(self, documents: list[Document], source_text: Callable[[str], str]) -> None:
        """Write each chunk's ``context`` field, generated from the extracted document the chunk was cut from.

        ``source_text`` returns the extracted document text the source loader published for a ``source_file``.
        """
        processor = self.contextual_processor
        if processor is None:
            return

        chunks_by_source: dict[str, list[Document]] = defaultdict(list)
        for doc in documents:
            source_file = doc.metadata.get("source_file")
            if not isinstance(source_file, str) or not source_file:
                raise ValueError(f"Chunk '{doc.id}' has no source_file to contextualize against")
            chunks_by_source[source_file].append(doc)

        for source_file, chunks in chunks_by_source.items():
            contexts = await processor.process_document(
                document_content=source_text(source_file),
                chunks=chunks,
                document_id=source_file,
            )
            for chunk, context in zip(chunks, contexts, strict=True):
                chunk.metadata["context"] = context[: self.context_max_chars].rstrip()

    def __str__(self) -> str:
        """String representation of the knowledge base."""
        return f"KnowledgeBase(name='{self.name}', chunk_size={self.chunk_size})"

    def __repr__(self) -> str:
        """Detailed string representation."""
        return f"KnowledgeBase(name='{self.name}', description='{self.description}', group='{self.group}')"

    async def save_to_database(
        self,
        *,
        published: bool = True,
        processing_status: str | None = None,
        session: AsyncSession | None = None,
    ) -> str:
        """Insert this new KB's row, in ``session``'s transaction when given (the caller commits).

        An existing row is never rewritten from this instance: each later writer changes only the keys it owns
        through ``update_knowledge_base_row``.
        """
        config = build_kb_config_dict(self)
        if processing_status is not None:
            config["source_config"] = with_processing_status(config["source_config"], processing_status)

        if self._tenant != resolved_tenant_name():
            raise ValueError(f"Knowledge base '{self.name}' belongs to another tenant's database")
        s3_bucket = get_tenant_s3_bucket_name(self._tenant)
        s3_prefix = f"knowledge_bases/{self._id}/"

        async def write(session: AsyncSession) -> None:
            await validate_knowledge_base_owner_in_session(session, self.owner_scope)
            existing = await session.scalar(
                sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == self._id).with_for_update()
            )
            if existing is not None:
                raise ValueError(f"Knowledge base '{self._id}' already exists; update only the keys a writer owns")
            session.add(
                KnowledgeBaseModel(
                    id=uuid.UUID(self._id),
                    name=self.name,
                    created_at=self.created_at,
                    is_public=self.is_public,
                    created_by_user_id=self.created_by_user_id,
                    description=self.description,
                    config=config,
                    s3_bucket=s3_bucket,
                    s3_prefix=s3_prefix,
                    extra_metadata=self.kb_metadata,
                    enrichment_completed_at=self.enrichment_completed_at,
                    published_at=sa.func.now() if published else sa.null(),
                    owner_provider=self.owner_scope.provider if self.owner_scope is not None else None,
                    owner_scope_type=self.owner_scope.scope_type if self.owner_scope is not None else None,
                    owner_scope_id=self.owner_scope.scope_id if self.owner_scope is not None else None,
                )
            )

        db = await get_database() if session is None else None
        async with write_scope(db, session) as scoped:
            await write(scoped)

        self._db_backed = True
        self.source_config = config["source_config"]
        self.persisted_cache_fingerprint = config["cache_fingerprint"]

        return self._id

    async def _write_source_paths(self) -> None:
        """Persist the source paths this instance just indexed and mark the KB ready."""
        source_paths = list(self.source_paths)
        chunkless_source_paths = sorted(self._chunkless_source_paths)
        written = await update_knowledge_base_row(
            self._id,
            lambda _current: {
                ("source_paths",): source_paths,
                ("chunkless_source_paths",): chunkless_source_paths,
                ("source_config", "processing_status"): "ready",
            },
            expected_updated_at=None,
        )
        if written is None:
            raise ValueError(f"Knowledge base '{self._id}' was deleted while its sources were indexed")
        self.source_config = with_processing_status(self.source_config, "ready")

    @classmethod
    async def load_from_database(
        cls,
        kb_id: str,
        *,
        include_unavailable: bool = False,
        include_inactive: bool = False,
        include_empty: bool = False,
        session: AsyncSession | None = None,
    ) -> KnowledgeBase | None:
        """Load KB from PostgreSQL by UUID.

        Runtime lookup excludes inactive indices. Management may include an
        explicitly published empty index; lifecycle recovery may include a
        provisional row without making it discoverable to either caller. The loaded KB's tenant is the tenant
        whose database the row was read from.
        """
        tenant = resolved_tenant_name()
        if tenant is None:
            raise RuntimeError("Loading a knowledge base requires a bound tenant database")
        db = await get_database()
        async with session_scope(db, session) as scoped:
            query = sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id)
            if not include_inactive:
                query = query.where(KnowledgeBaseModel.manageable() if include_empty else KnowledgeBaseModel.live())
            if not include_unavailable:
                query = query.where(KnowledgeBaseModel.available.is_(True))
            result = await scoped.execute(query)
            record = result.scalar_one_or_none()

            if not record:
                return None

            settings, cache_fingerprint = parse_stored_config(record.config)
            kb = cls(
                name=cast(str, record.name),
                description=cast(str | None, record.description) or "",
                tenant=tenant,
                settings=settings,
                is_public=cast(bool, record.is_public),
                created_by_user_id=cast(str | None, record.created_by_user_id),
                owner_scope=owner_scope_from_columns(
                    cast(str | None, record.owner_provider),
                    cast(str | None, record.owner_scope_type),
                    cast(str | None, record.owner_scope_id),
                ),
                kb_metadata=cast(dict[str, Any] | None, record.extra_metadata),
                kb_id=str(record.id),
            )
            kb._db_backed = True
            kb.persisted_cache_fingerprint = cache_fingerprint
            kb.available = bool(record.available)
            created_at = cast(datetime | None, record.created_at)
            updated_at = cast(datetime | None, record.updated_at)
            if created_at is not None:
                kb.created_at = created_at
            if updated_at is not None:
                kb.updated_at = updated_at
            kb.enrichment_completed_at = cast(datetime | None, record.enrichment_completed_at)

            return kb

    @property
    def is_public(self) -> bool:
        """Check if this KB is public."""
        return self._is_public

    @property
    def created_by_user_id(self) -> str | None:
        """Get user ID that created this KB."""
        return self._created_by_user_id
