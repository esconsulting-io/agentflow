"""Transactional persistence for the process-global provider model catalog."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, MetaData, String, Table, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import SQLAlchemyError

from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    insert_provider_rate_card_in_session,
    invalidate_provider_rate_card_headers,
)
from framework.control_database import (
    ControlDatabaseError as ModelCatalogStoreError,
    close_control_database,
    control_database_configured,
    control_database_engine,
    ensure_control_database_identity,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


_metadata = MetaData()
_snapshots = Table(
    "model_catalog_snapshots",
    _metadata,
    Column("snapshot_id", String(128), primary_key=True),
    Column("schema_version", Integer, nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
    Column("source_versions", JSONB, nullable=False),
    Column("content_digest", String(64), nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("stored_at", DateTime(timezone=True), nullable=False),
)
_head = Table(
    "model_catalog_head",
    _metadata,
    Column("singleton_id", Integer, primary_key=True),
    Column("snapshot_id", String(128), ForeignKey("model_catalog_snapshots.snapshot_id"), nullable=True),
    Column("revision", BigInteger, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)
_history = Table(
    "model_catalog_head_history",
    _metadata,
    Column("revision", BigInteger, primary_key=True),
    Column("snapshot_id", String(128), ForeignKey("model_catalog_snapshots.snapshot_id"), nullable=False),
    Column("action", String(16), nullable=False),
    Column("committed_at", DateTime(timezone=True), nullable=False),
)
_REFRESH_ADVISORY_LOCK_ID = 6_741_802_113


@dataclass(frozen=True)
class CatalogStoreState:
    """The single database-authoritative catalog head."""

    payload: dict[str, Any]
    revision: int
    committed_at: datetime


@dataclass(frozen=True)
class CatalogStoreHead:
    """Compact catalog head used to suppress unchanged replica work."""

    snapshot_id: str
    revision: int
    committed_at: datetime


@dataclass(frozen=True)
class CatalogCommitResult:
    """Result of a compare-and-swap publication attempt."""

    committed: bool
    state: CatalogStoreState


def database_catalog_persistence_configured() -> bool:
    """Return whether the installation control database is configured."""
    return control_database_configured()


def _fetched_at(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Catalog snapshot fetched_at must be an ISO timestamp")
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _snapshot_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, Mapping):
        raise ValueError("Catalog snapshot payload is missing its snapshot object")
    return snapshot


def _snapshot_values(payload: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = _snapshot_payload(payload)
    snapshot_id = snapshot.get("snapshot_id")
    schema_version = payload.get("schema_version")
    source_versions = snapshot.get("source_versions")
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise ValueError("Catalog snapshot id is invalid")
    if not isinstance(schema_version, int) or not isinstance(source_versions, Mapping):
        raise ValueError("Catalog snapshot metadata is invalid")
    stored_payload = dict(payload)
    content_digest = hashlib.sha256(
        json.dumps(stored_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return {
        "snapshot_id": snapshot_id,
        "schema_version": schema_version,
        "fetched_at": _fetched_at(snapshot.get("fetched_at")),
        "source_versions": dict(source_versions),
        "content_digest": content_digest,
        "payload": stored_payload,
    }


async def _locked_head(connection: Any) -> Mapping[str, Any]:
    await connection.execute(
        insert(_head)
        .values(singleton_id=1, snapshot_id=None, revision=0)
        .on_conflict_do_nothing(index_elements=[_head.c.singleton_id])
    )
    return (
        (
            await connection.execute(
                select(_head.c.snapshot_id, _head.c.revision, _head.c.updated_at)
                .where(_head.c.singleton_id == 1)
                .with_for_update()
            )
        )
        .mappings()
        .one()
    )


async def _state_for_head(connection: Any, head_row: Mapping[Any, Any]) -> CatalogStoreState:
    snapshot_id = head_row["snapshot_id"]
    if not isinstance(snapshot_id, str):
        raise RuntimeError("Global model catalog head is empty")
    row = (
        (
            await connection.execute(
                select(_snapshots.c.payload, _snapshots.c.content_digest).where(_snapshots.c.snapshot_id == snapshot_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or not isinstance(row["payload"], Mapping):
        raise RuntimeError(f"Global model catalog head references missing snapshot {snapshot_id!r}")
    payload = dict(row["payload"])
    actual_digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    if actual_digest != row["content_digest"]:
        raise RuntimeError(f"Global model catalog snapshot {snapshot_id!r} failed immutable digest verification")
    return CatalogStoreState(
        payload=payload,
        revision=int(head_row["revision"]),
        committed_at=head_row["updated_at"],
    )


async def commit_model_catalog_snapshot(
    payload: Mapping[str, Any],
    *,
    expected_revision: int,
    provider_rate_cards: Sequence[ProviderRateCard] = (),
) -> CatalogCommitResult | None:
    """Atomically publish an immutable snapshot and its candidate rate cards.

    A failed compare-and-swap returns the winning database state so the caller
    can converge immediately without inserting the losing cards. ``None`` means
    the whole transaction failed or the dedicated global store is not configured.
    """
    if not database_catalog_persistence_configured():
        return None
    await ensure_control_database_identity()
    values = _snapshot_values(payload)
    try:
        async with control_database_engine().begin() as connection:
            head_row = await _locked_head(connection)
            if int(head_row["revision"]) != expected_revision:
                return CatalogCommitResult(False, await _state_for_head(connection, head_row))

            existing = (
                (
                    await connection.execute(
                        select(_snapshots.c.payload, _snapshots.c.content_digest).where(
                            _snapshots.c.snapshot_id == values["snapshot_id"]
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None and (
                existing["payload"] != values["payload"] or existing["content_digest"] != values["content_digest"]
            ):
                raise ValueError(
                    f"Catalog snapshot id {values['snapshot_id']!r} was reused for different immutable content"
                )
            await connection.execute(insert(_snapshots).values(**values).on_conflict_do_nothing())
            for rate_card in provider_rate_cards:
                await insert_provider_rate_card_in_session(
                    connection,
                    rate_card,
                    catalog_snapshot_id=None,
                )
            revision = expected_revision + 1
            committed_at = (
                await connection.execute(
                    _head.update()
                    .where(_head.c.singleton_id == 1, _head.c.revision == expected_revision)
                    .values(snapshot_id=values["snapshot_id"], revision=revision, updated_at=text("now()"))
                    .returning(_head.c.updated_at)
                )
            ).scalar_one()
            await connection.execute(
                insert(_history).values(
                    revision=revision,
                    snapshot_id=values["snapshot_id"],
                    action="refresh",
                    committed_at=committed_at,
                )
            )
            committed = CatalogCommitResult(
                True,
                CatalogStoreState(dict(values["payload"]), revision, committed_at),
            )
        # The published cards and the new catalog head both change which card is
        # effective, so cached selections must not outlive this commit.
        invalidate_provider_rate_card_headers()
        return committed
    except (ImportError, OSError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        logger.warning(
            f"Model catalog database commit failed: {exc}",
            event="model_catalog.database_commit_failed",
            data={"snapshot_id": values.get("snapshot_id"), "expected_revision": expected_revision},
        )
        return None


async def load_model_catalog_state() -> CatalogStoreState | None:
    """Load the committed database head, surfacing configured-store failures."""
    if not database_catalog_persistence_configured():
        return None
    await ensure_control_database_identity()
    try:
        async with control_database_engine().connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(_head.c.snapshot_id, _head.c.revision, _head.c.updated_at).where(
                            _head.c.singleton_id == 1,
                            _head.c.snapshot_id.is_not(None),
                        )
                    )
                )
                .mappings()
                .first()
            )
            return await _state_for_head(connection, row) if row is not None else None
    except (ImportError, OSError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        logger.warning(
            f"Model catalog database load failed: {exc}",
            event="model_catalog.database_load_failed",
        )
        raise ModelCatalogStoreError(f"Configured model catalog database could not be loaded: {exc}") from exc


async def load_model_catalog_head() -> CatalogStoreHead | None:
    """Load only the committed head metadata, surfacing configured-store failures."""
    if not database_catalog_persistence_configured():
        return None
    await ensure_control_database_identity()
    try:
        async with control_database_engine().connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(_head.c.snapshot_id, _head.c.revision, _head.c.updated_at).where(
                            _head.c.singleton_id == 1,
                            _head.c.snapshot_id.is_not(None),
                        )
                    )
                )
                .mappings()
                .first()
            )
    except (ImportError, OSError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        logger.warning(
            f"Model catalog database head load failed: {exc}",
            event="model_catalog.database_head_load_failed",
        )
        raise ModelCatalogStoreError(f"Configured model catalog database head could not be loaded: {exc}") from exc
    if row is None:
        return None
    snapshot_id = row["snapshot_id"]
    if not isinstance(snapshot_id, str):
        raise ModelCatalogStoreError("Configured model catalog database head has an invalid snapshot id")
    return CatalogStoreHead(snapshot_id, int(row["revision"]), row["updated_at"])


async def rollback_model_catalog_head(*, expected_revision: int) -> CatalogCommitResult | None:
    """Atomically point the head at the most recent distinct committed snapshot."""
    if not database_catalog_persistence_configured():
        return None
    await ensure_control_database_identity()
    try:
        async with control_database_engine().begin() as connection:
            head_row = await _locked_head(connection)
            if int(head_row["revision"]) != expected_revision:
                return CatalogCommitResult(False, await _state_for_head(connection, head_row))
            current_snapshot_id = head_row["snapshot_id"]
            target_snapshot_id = await connection.scalar(
                select(_history.c.snapshot_id)
                .where(
                    _history.c.revision < expected_revision,
                    _history.c.snapshot_id != current_snapshot_id,
                )
                .order_by(_history.c.revision.desc())
                .limit(1)
            )
            if not isinstance(target_snapshot_id, str):
                return None
            revision = expected_revision + 1
            committed_at = (
                await connection.execute(
                    _head.update()
                    .where(_head.c.singleton_id == 1, _head.c.revision == expected_revision)
                    .values(snapshot_id=target_snapshot_id, revision=revision, updated_at=text("now()"))
                    .returning(_head.c.updated_at)
                )
            ).scalar_one()
            await connection.execute(
                insert(_history).values(
                    revision=revision,
                    snapshot_id=target_snapshot_id,
                    action="rollback",
                    committed_at=committed_at,
                )
            )
            state = await _state_for_head(
                connection,
                {"snapshot_id": target_snapshot_id, "revision": revision, "updated_at": committed_at},
            )
            return CatalogCommitResult(True, state)
    except (ImportError, OSError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        logger.warning(
            f"Model catalog database rollback failed: {exc}",
            event="model_catalog.database_rollback_failed",
            data={"expected_revision": expected_revision},
        )
        return None


@asynccontextmanager
async def model_catalog_refresh_lease() -> AsyncIterator[bool]:
    """Elect one database-backed replica to fetch sources for this refresh cycle."""
    if not database_catalog_persistence_configured():
        yield True
        return
    await ensure_control_database_identity()
    connection = await control_database_engine().connect()
    acquired = False
    try:
        acquired = bool(
            await connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": _REFRESH_ADVISORY_LOCK_ID},
            )
        )
        yield acquired
    finally:
        if acquired:
            await connection.execute(
                text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": _REFRESH_ADVISORY_LOCK_ID}
            )
        await connection.close()


async def close_model_catalog_store() -> None:
    """Dispose the installation control engine during application shutdown."""
    await close_control_database()
