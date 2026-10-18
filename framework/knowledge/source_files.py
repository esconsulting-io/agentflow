"""Knowledge-base file custody, durable generations, and read-only source inventory."""

from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path
import re
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_async_session
from framework.database.migration_models import KBSourceFileModel
from framework.knowledge.kb_source_objects import validate_kb_source_object_key
from framework.security.redaction import redact_text

if TYPE_CHECKING:
    from framework.batch.job_store import BatchJobOwnership
    from framework.knowledge.creation_ownership import CreationWorkerOwnership

SourceFileState = Literal["uploaded", "queued", "processing", "indexed", "empty", "failed", "removed"]


class SourceGenerationConflict(ValueError):
    """An ingestion snapshot no longer owns the source it is trying to publish."""


class SourceVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    document_id: StrictStr = Field(min_length=1, max_length=255)
    generation: UUID

    @field_validator("document_id")
    @classmethod
    def exact_document_id(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("document_id must be an exact non-empty identifier")
        return value


class SourceFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    document_id: StrictStr = Field(min_length=1, max_length=255)
    object_key: StrictStr = Field(min_length=1, max_length=1000)
    source_file: StrictStr = Field(min_length=1, max_length=500)
    original_filename: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    media_type: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    size_bytes: StrictInt | None = Field(default=None, ge=0)
    checksum_sha256: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("document_id")
    @classmethod
    def exact_document_id(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("document_id must be an exact non-empty identifier")
        return value


class SourceFileRecord(SourceFileInput):
    kb_id: UUID
    state: SourceFileState
    generation: UUID
    processing_fingerprint: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    published_generation: UUID | None
    error_message: StrictStr | None
    chunk_count: StrictInt = Field(ge=0)
    created_at: datetime
    updated_at: datetime
    replaces_document_id: StrictStr | None = None
    replaces_generation: UUID | None = None


class SourceFilePage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    sources: list[SourceFileRecord]
    total_count: StrictInt = Field(ge=0)
    processing_count: StrictInt = Field(ge=0)
    inventory_managed: bool
    has_more: bool
    next_cursor: StrictStr | None


def verify_local_source_file(local_path: str, source: SourceFileInput) -> str:
    """Verify exact retained bytes before storage, provider work, or publication."""
    path = Path(local_path)
    with path.open("rb") as original:
        checksum = hashlib.file_digest(original, "sha256").hexdigest()
    if source.checksum_sha256 is not None and source.checksum_sha256 != checksum:
        raise SourceGenerationConflict("Retained source checksum differs from the admitted original")
    if source.size_bytes is not None and path.stat().st_size != source.size_bytes:
        raise SourceGenerationConflict("Retained source size differs from the admitted original")
    return checksum


class SourceIngestItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    source_version: SourceVersion


class SourceProcessingFailure(SourceVersion):
    error_message: StrictStr = Field(min_length=1, max_length=1000)


class SourceRemoval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    object_key: StrictStr
    chunks_deleted: StrictInt = Field(ge=0)


async def register_source_files_in_session(
    session: AsyncSession,
    *,
    kb_id: UUID,
    sources: list[SourceFileInput],
    state: Literal["uploaded", "queued"],
    replacement: SourceVersion | None = None,
    denied_document_ids: tuple[str, ...] = (),
    denied_file_names: tuple[str, ...] = (),
) -> list[SourceVersion]:
    """Register exact originals in the same transaction as the caller's durable job.

    No upsert: an object key already in custody needs an explicit new generation,
    never a silent overwrite of another source's identity or original bytes.
    """
    if not sources:
        raise ValueError("At least one source is required")
    if len({source.document_id for source in sources}) != len(sources):
        raise ValueError("Source document ids must be unique")
    fingerprint = await lock_kb_source_custody_in_session(session, kb_id=kb_id)
    if any(
        source.document_id in denied_document_ids
        or source.original_filename in denied_file_names
        or source.source_file in denied_file_names
        for source in sources
    ):
        raise SourceGenerationConflict("One or more uploaded sources are unavailable in this scope.")
    if replacement is not None:
        if len(sources) != 1 or sources[0].document_id == replacement.document_id:
            raise ValueError("Replacement requires one new original and a distinct retained source")
        target = (
            (
                await session.execute(
                    sa.text(
                        "SELECT generation, state, original_filename, source_file FROM kb_source_files "
                        "WHERE kb_id=:kb_id AND document_id=:document_id FOR UPDATE"
                    ),
                    {"kb_id": kb_id, "document_id": replacement.document_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            target is None
            or target["generation"] != replacement.generation
            or target["state"] == "removed"
            or replacement.document_id in denied_document_ids
            or target["original_filename"] in denied_file_names
            or target["source_file"] in denied_file_names
        ):
            raise SourceGenerationConflict("The replacement target changed or is unavailable. Reload the file list.")
    rows = []
    versions = []
    for source in sources:
        validate_kb_source_object_key(source.object_key, kb_id=str(kb_id))
        version = SourceVersion(document_id=source.document_id, generation=uuid4())
        versions.append(version)
        rows.append(
            {
                **source.model_dump(),
                "kb_id": kb_id,
                "state": state,
                "generation": version.generation,
                "processing_fingerprint": fingerprint,
                "replaces_document_id": replacement.document_id if replacement is not None else None,
                "replaces_generation": replacement.generation if replacement is not None else None,
            }
        )
    await session.execute(insert(KBSourceFileModel), rows)
    return versions


async def lock_kb_source_custody_in_session(session: AsyncSession, *, kb_id: UUID) -> str:
    """Serialize registration/removal with canonical index writes, including missing rows."""
    row = (
        (
            await session.execute(
                sa.text(
                    "SELECT id, config->>'cache_fingerprint' AS processing_fingerprint "
                    "FROM knowledge_bases WHERE id = :kb_id FOR UPDATE"
                ),
                {"kb_id": kb_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise SourceGenerationConflict("Knowledge base was removed before its sources could change")
    fingerprint = row["processing_fingerprint"]
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise SourceGenerationConflict(
            "Knowledge base needs explicit processing-settings adoption before source admission"
        )
    return fingerprint


async def admit_initial_source_files(
    *,
    kb_id: UUID,
    sources: list[SourceFileInput],
    processing_fingerprint: str,
    creation_ownership: CreationWorkerOwnership | None = None,
) -> list[SourceVersion]:
    """Admit an unpublished creation snapshot, or resume that exact snapshot.

    Creation's resource ledger owns storage compensation. A resumed attempt
    must retain the same identities and bytes; it cannot repair or adopt a
    different source set by overwriting custody.
    """
    if not sources or len({source.document_id for source in sources}) != len(sources):
        raise ValueError("Initial sources must be non-empty and refer to unique documents")
    if re.fullmatch(r"[0-9a-f]{64}", processing_fingerprint) is None:
        raise ValueError("Initial processing fingerprint must be exact")
    async with get_async_session() as session:
        if creation_ownership is not None:
            from framework.knowledge.creation_ownership import lock_creation_worker_in_session

            await lock_creation_worker_in_session(session, creation_ownership, kb_id=kb_id)
        fingerprint = await lock_kb_source_custody_in_session(session, kb_id=kb_id)
        if await session.scalar(
            sa.text("SELECT (is_active OR source_index_empty) FROM knowledge_bases WHERE id = :kb_id"), {"kb_id": kb_id}
        ):
            raise SourceGenerationConflict("Initial sources cannot be admitted to a published knowledge base")
        existing = (
            (
                await session.execute(
                    sa.select(KBSourceFileModel.__table__)
                    .where(KBSourceFileModel.kb_id == kb_id)
                    .order_by(KBSourceFileModel.document_id)
                )
            )
            .mappings()
            .all()
        )
        if not existing:
            # Model preparation can select a tenant-specific embedding model.
            # Pin only its fingerprint while this unpublished row is locked;
            # never rewrite settings or deactivate a published KB to admit it.
            await session.execute(
                sa.text(
                    "UPDATE knowledge_bases SET config=jsonb_set(config, '{cache_fingerprint}', "
                    "to_jsonb(CAST(:fingerprint AS text))) WHERE id=:kb_id"
                ),
                {"kb_id": kb_id, "fingerprint": processing_fingerprint},
            )
            versions = await register_source_files_in_session(session, kb_id=kb_id, sources=sources, state="queued")
        else:
            expected = {source.document_id: source for source in sources}
            if (
                fingerprint != processing_fingerprint
                or len(existing) != len(expected)
                or any(
                    row["document_id"] not in expected
                    or row["state"] == "removed"
                    or row["processing_fingerprint"] != fingerprint
                    or any(row[key] != value for key, value in expected[row["document_id"]].model_dump().items())
                    for row in existing
                )
            ):
                raise SourceGenerationConflict("Creation source custody differs from its retained input snapshot")
            by_id = {row["document_id"]: row["generation"] for row in existing}
            versions = [
                SourceVersion(document_id=source.document_id, generation=by_id[source.document_id])
                for source in sources
            ]
        await session.commit()
    return versions


async def advance_source_generations_in_session(
    session: AsyncSession,
    *,
    kb_id: UUID,
    versions: list[SourceVersion],
    failed_only: bool = False,
    denied_document_ids: tuple[str, ...] = (),
    denied_file_names: tuple[str, ...] = (),
) -> list[SourceVersion]:
    """Admit retry/reindex generations in the caller's job transaction, retaining the published index."""
    if not versions or len({version.document_id for version in versions}) != len(versions):
        raise ValueError("Source versions must be non-empty and refer to unique documents")
    fingerprint = await lock_kb_source_custody_in_session(session, kb_id=kb_id)
    rows = (
        (
            await session.execute(
                sa.text(
                    "SELECT document_id, generation, state, original_filename, source_file FROM kb_source_files "
                    "WHERE kb_id = :kb_id AND document_id = ANY(CAST(:ids AS text[])) "
                    "ORDER BY document_id FOR UPDATE"
                ),
                {"kb_id": kb_id, "ids": [version.document_id for version in versions]},
            )
        )
        .mappings()
        .all()
    )
    expected = {version.document_id: version.generation for version in versions}
    denied_ids = set(denied_document_ids)
    denied_names = set(denied_file_names)
    if len(rows) != len(versions) or any(
        row["generation"] != expected[row["document_id"]]
        or row["state"] == "removed"
        or (failed_only and row["state"] != "failed")
        or row["document_id"] in denied_ids
        or row["original_filename"] in denied_names
        or row["source_file"] in denied_names
        for row in rows
    ):
        raise SourceGenerationConflict("Sources changed, are unavailable, or cannot be retried. Reload the file list.")
    admitted = [SourceVersion(document_id=version.document_id, generation=uuid4()) for version in versions]
    await session.execute(
        sa.text(
            "UPDATE kb_source_files s SET generation = requested.generation, state = 'queued', "
            "processing_fingerprint = :fingerprint, error_message = NULL, updated_at = NOW() FROM "
            "unnest(CAST(:ids AS text[]), CAST(:generations AS uuid[])) AS requested(document_id, generation) "
            "WHERE s.kb_id = :kb_id AND s.document_id = requested.document_id"
        ),
        {
            "kb_id": kb_id,
            "ids": list(expected),
            "generations": [version.generation for version in admitted],
            "fingerprint": fingerprint,
        },
    )
    return admitted


async def begin_source_processing(
    *,
    kb_id: UUID,
    versions: list[SourceVersion],
    processing_fingerprint: str,
    job_ownership: BatchJobOwnership | None = None,
    creation_ownership: CreationWorkerOwnership | None = None,
) -> list[SourceFileRecord]:
    """Claim one job page before any object download, extraction, or provider work.

    Previously published generations stay searchable during processing. A replay
    after publication returns the terminal source so the worker can checkpoint it
    without charging for extraction and embeddings again.
    """
    if not versions or len({version.document_id for version in versions}) != len(versions):
        raise ValueError("Source versions must be non-empty and refer to unique documents")
    async with get_async_session() as session:
        if creation_ownership is not None:
            from framework.knowledge.creation_ownership import lock_creation_worker_in_session

            await lock_creation_worker_in_session(session, creation_ownership, kb_id=kb_id)
        if job_ownership is not None:
            from framework.batch.job_store import lock_processing_claim_in_session

            await lock_processing_claim_in_session(session, job_ownership)
        current_fingerprint = await lock_kb_source_custody_in_session(session, kb_id=kb_id)
        if processing_fingerprint != current_fingerprint:
            raise SourceGenerationConflict("Worker processing settings differ from the current knowledge base")
        rows = (
            (
                await session.execute(
                    sa.text(
                        """
                        WITH locked AS (
                            SELECT kb_id, document_id, object_key, source_file, original_filename,
                                   media_type, size_bytes, checksum_sha256, state, generation,
                                   processing_fingerprint, published_generation, error_message, created_at, updated_at,
                                   replaces_document_id, replaces_generation
                            FROM kb_source_files
                            WHERE kb_id = :kb_id AND document_id = ANY(CAST(:ids AS text[]))
                            ORDER BY document_id FOR UPDATE
                        ), indexed AS (
                            SELECT d.document_id, COUNT(*) AS chunk_count,
                                   BOOL_AND(d.s3_key IS NOT DISTINCT FROM l.object_key
                                       AND d.source_file IS NOT DISTINCT FROM l.source_file
                                       AND (l.checksum_sha256 IS NULL
                                            OR d.file_hash IS NOT DISTINCT FROM l.checksum_sha256)) AS matches_source
                            FROM kb_documents d JOIN locked l
                              ON d.kb_id = l.kb_id AND d.document_id = l.document_id
                            GROUP BY d.document_id
                        )
                        SELECT l.*, COALESCE(i.chunk_count, 0) AS chunk_count, i.matches_source
                        FROM locked l LEFT JOIN indexed i USING (document_id)
                        ORDER BY l.document_id
                        """
                    ),
                    {"kb_id": kb_id, "ids": [version.document_id for version in versions]},
                )
            )
            .mappings()
            .all()
        )
        expected = {version.document_id: version.generation for version in versions}
        if len(rows) != len(versions) or any(
            row["generation"] != expected[row["document_id"]]
            or row["state"] == "removed"
            or row["processing_fingerprint"] != current_fingerprint
            for row in rows
        ):
            raise SourceGenerationConflict(
                "Source changed, was removed, or needs a retry for current processing settings"
            )
        if any(
            (
                row["state"] == "indexed"
                and (
                    row["published_generation"] != row["generation"]
                    or row["chunk_count"] == 0
                    or row["matches_source"] is not True
                )
            )
            or (row["state"] == "empty" and (row["published_generation"] is not None or row["chunk_count"] != 0))
            for row in rows
        ):
            raise SourceGenerationConflict("Published source projection is incomplete; reindex is required")
        records = {
            row["document_id"]: SourceFileRecord.model_validate(
                {key: value for key, value in row.items() if key != "matches_source"}
            )
            for row in rows
        }
        pending_ids = [row["document_id"] for row in rows if row["state"] not in {"indexed", "empty"}]
        if pending_ids:
            await session.execute(
                sa.text(
                    "UPDATE kb_source_files SET state = 'processing', error_message = NULL, updated_at = NOW() "
                    "WHERE kb_id = :kb_id AND document_id = ANY(CAST(:ids AS text[]))"
                ),
                {"kb_id": kb_id, "ids": pending_ids},
            )
        await session.commit()
    pending = set(pending_ids)
    return [
        records[version.document_id].model_copy(update={"state": "processing", "error_message": None})
        if version.document_id in pending
        else records[version.document_id]
        for version in versions
    ]


async def fail_source_processing(
    *,
    kb_id: UUID,
    failures: list[SourceProcessingFailure],
    job_ownership: BatchJobOwnership | None = None,
    creation_ownership: CreationWorkerOwnership | None = None,
) -> None:
    """Persist bounded safe diagnostics only for attempts that still own their source."""
    if not failures:
        return
    if len({failure.document_id for failure in failures}) != len(failures):
        raise ValueError("Source failures must refer to unique documents")
    async with get_async_session() as session:
        if creation_ownership is not None:
            from framework.knowledge.creation_ownership import lock_creation_worker_in_session

            await lock_creation_worker_in_session(session, creation_ownership, kb_id=kb_id)
        if job_ownership is not None:
            from framework.batch.job_store import lock_processing_claim_in_session

            await lock_processing_claim_in_session(session, job_ownership)
        await session.execute(
            sa.text(
                "UPDATE kb_source_files s SET state = 'failed', error_message = failed.message, updated_at = NOW() "
                "FROM unnest(CAST(:ids AS text[]), CAST(:generations AS uuid[]), CAST(:messages AS text[])) "
                "AS failed(document_id, generation, message) "
                "WHERE s.kb_id = :kb_id AND s.document_id = failed.document_id "
                "AND s.generation = failed.generation AND s.state IN ('queued', 'processing', 'failed')"
            ),
            {
                "kb_id": kb_id,
                "ids": [failure.document_id for failure in failures],
                "generations": [failure.generation for failure in failures],
                "messages": [redact_text(failure.error_message) for failure in failures],
            },
        )
        await session.commit()


async def list_source_files(
    *, kb_id: UUID, after_document_id: str | None = None, limit: int = 100
) -> list[SourceFileRecord]:
    """Read one ordered source page without storage or runtime initialization."""
    return (await read_source_file_page(kb_id=kb_id, after_document_id=after_document_id, limit=limit)).sources


async def source_custody_exists(*, kb_id: UUID) -> bool:
    """Identify retained custody, including tombstones, before legacy mutations do any work."""
    async with get_async_session() as session:
        return (
            await session.execute(
                sa.text("SELECT EXISTS (SELECT 1 FROM kb_source_files WHERE kb_id=:id)"), {"id": kb_id}
            )
        ).scalar_one()


async def read_source_file_page(
    *,
    kb_id: UUID,
    after_document_id: str | None = None,
    limit: int = 100,
    denied_document_ids: tuple[str, ...] = (),
    denied_file_names: tuple[str, ...] = (),
    filename_query: str | None = None,
) -> SourceFilePage:
    """Apply file decisions before pagination and totals in one read-only database query."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("Source page limit must be an integer from 1 through 1000")
    if after_document_id is not None and (
        not isinstance(after_document_id, str)
        or not after_document_id
        or after_document_id != after_document_id.strip()
        or len(after_document_id) > 255
    ):
        raise ValueError("Source cursor must be an exact document identifier")
    if filename_query is not None and (
        not isinstance(filename_query, str) or not filename_query.strip() or len(filename_query) > 255
    ):
        raise ValueError("Filename query must be nonempty text of at most 255 characters")
    if any(not isinstance(value, str) for values in (denied_document_ids, denied_file_names) for value in values):
        raise ValueError("File access decisions must contain exact string identifiers or names")
    filename_pattern = (
        "%" + filename_query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        if filename_query is not None
        else None
    )
    async with get_async_session() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        """
                    WITH visible AS (
                        SELECT kb_id, document_id, object_key, source_file, original_filename,
                               media_type, size_bytes, checksum_sha256, state, generation,
                               processing_fingerprint, published_generation, error_message, created_at, updated_at,
                               replaces_document_id, replaces_generation
                        FROM kb_source_files
                        WHERE kb_id = :kb_id AND state <> 'removed'
                          AND document_id NOT IN (
                              SELECT unnest(CAST(:denied_ids AS text[]))
                          )
                          AND source_file NOT IN (
                              SELECT unnest(CAST(:denied_names AS text[]))
                          )
                          AND (original_filename IS NULL OR original_filename NOT IN (
                              SELECT unnest(CAST(:denied_names AS text[]))
                          ))
                          AND (CAST(:filename_pattern AS text) IS NULL
                               OR original_filename ILIKE CAST(:filename_pattern AS text) ESCAPE '\\')
                    ), summary AS (
                        SELECT COUNT(*) AS total_count,
                               COUNT(*) FILTER (WHERE state IN ('uploaded', 'queued', 'processing')) AS processing_count
                        FROM visible
                    ), page AS (
                        SELECT * FROM visible
                        WHERE CAST(:after_id AS text) IS NULL OR document_id > CAST(:after_id AS text)
                        ORDER BY document_id LIMIT :limit
                    ), indexed AS (
                        SELECT d.document_id, COUNT(*) AS chunk_count
                        FROM kb_documents d JOIN page p
                          ON p.kb_id = d.kb_id AND p.document_id = d.document_id
                        GROUP BY d.document_id
                    )
                    SELECT p.*, COALESCE(i.chunk_count, 0) AS chunk_count, s.total_count, s.processing_count,
                           EXISTS (SELECT 1 FROM kb_source_files WHERE kb_id = :kb_id) AS inventory_managed
                    FROM summary s LEFT JOIN page p ON true
                    LEFT JOIN indexed i ON i.document_id = p.document_id
                    ORDER BY p.document_id
                    """
                    ),
                    {
                        "kb_id": kb_id,
                        "after_id": after_document_id,
                        "limit": limit + 1,
                        "denied_ids": list(denied_document_ids),
                        "denied_names": list(denied_file_names),
                        "filename_pattern": filename_pattern,
                    },
                )
            )
            .mappings()
            .all()
        )
    sources = [
        SourceFileRecord.model_validate(
            {
                key: value
                for key, value in row.items()
                if key not in {"total_count", "processing_count", "inventory_managed"}
            }
        )
        for row in rows
        if row["document_id"] is not None
    ]
    has_more = len(sources) > limit
    sources = sources[:limit]
    return SourceFilePage(
        sources=sources,
        total_count=rows[0]["total_count"],
        processing_count=rows[0]["processing_count"],
        inventory_managed=rows[0]["inventory_managed"],
        has_more=has_more,
        next_cursor=sources[-1].document_id if has_more else None,
    )
