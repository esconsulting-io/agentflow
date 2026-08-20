"""Durable, immutable policy snapshots for scoped runtime sessions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any
import uuid

import sqlalchemy as sa

from config.settings import RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import RuntimeScopePolicySnapshot

MAX_RUNTIME_POLICY_TTL = timedelta(hours=1)
RUNTIME_POLICY_RETENTION = timedelta(days=30)


class RuntimeScopePolicySnapshotError(RuntimeError):
    """A runtime snapshot is absent, expired, revoked, or bound elsewhere."""


@dataclass(frozen=True)
class RuntimePolicySnapshot:
    id: uuid.UUID
    tenant_name: str
    principal_id: str
    principal_type: str
    provider: str
    canonical_partition_key: str
    policy_revision: uuid.UUID
    policy_digest: str
    payload: dict[str, Any]
    scope_path: list[dict[str, Any]]
    created_at: datetime
    expires_at: datetime


def canonical_scope_partition(tenant_name: str, scope_path: list[dict[str, Any]]) -> str:
    """Return a versioned collision-resistant key for an exact canonical scope path."""
    if not isinstance(tenant_name, str) or not tenant_name or tenant_name != tenant_name.strip():
        raise ValueError("Runtime scope partition requires a canonical tenant name.")
    segments: list[list[str]] = []
    for raw in scope_path:
        if not isinstance(raw, dict):
            raise ValueError("Runtime scope path segments must be objects.")
        provider = str(raw.get("provider") or "").strip()
        scope_type = str(raw.get("scopeType") or "").strip()
        scope_id = str(raw.get("scopeId") or "").strip()
        if not provider or not scope_type or not scope_id:
            raise ValueError("Runtime scope path segments require provider, scopeType, and scopeId.")
        segments.append([provider, scope_type, scope_id])
    canonical = {"path": segments, "tenant": tenant_name, "version": 1}
    digest = hashlib.sha256(_canonical_payload_bytes(canonical)).hexdigest()
    return f"scope:v1:sha256:{digest}"


def _canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def policy_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_payload_bytes(payload)).hexdigest()


def resource_keys_for_payload(payload: dict[str, Any]) -> list[str]:
    detail = payload.get("effectiveConfigDetail")
    decisions = detail.get("resourceDecisions") if isinstance(detail, dict) else None
    if not isinstance(decisions, list):
        return []
    keys = {
        f"{item.get('resource_type')}:{item.get('resource_id')}"
        for item in decisions
        if isinstance(item, dict) and item.get("resource_type") and item.get("resource_id")
    }
    return sorted(keys)


class RuntimeScopePolicySnapshotService:
    """Persist and validate runtime policy using one tenant-database query per operation."""

    async def revoke_affected(
        self,
        *,
        tenant_name: str,
        resource_key: str,
        partition_keys: tuple[str, ...],
        now: datetime | None = None,
    ) -> int:
        """Revoke every active affected snapshot with one set-based update."""
        if not partition_keys:
            return 0
        revoked_at = now or datetime.now(timezone.utc)
        async with tenant_context(tenant_name):
            database = await get_database()
            async with database.async_session_factory() as session, session.begin():
                result = await session.execute(
                    sa.update(RuntimeScopePolicySnapshot)
                    .where(
                        RuntimeScopePolicySnapshot.revoked_at.is_(None),
                        RuntimeScopePolicySnapshot.canonical_partition_key.in_(partition_keys),
                        RuntimeScopePolicySnapshot.resource_keys.contains([resource_key]),
                    )
                    .values(revoked_at=revoked_at)
                )
        return int(result.rowcount or 0)

    async def cleanup_expired(
        self,
        *,
        tenant_name: str,
        now: datetime | None = None,
        limit: int | None = None,
    ) -> int:
        batch_limit = RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE if limit is None else limit
        if (
            not isinstance(batch_limit, int)
            or isinstance(batch_limit, bool)
            or not 1 <= batch_limit <= RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE
        ):
            raise ValueError(
                "Runtime scope policy snapshot cleanup limit must be between 1 and "
                f"{RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE}."
            )
        cutoff = (now or datetime.now(timezone.utc)) - RUNTIME_POLICY_RETENTION
        expired_ids = (
            sa.select(RuntimeScopePolicySnapshot.id)
            .where(RuntimeScopePolicySnapshot.expires_at < cutoff)
            .order_by(RuntimeScopePolicySnapshot.expires_at, RuntimeScopePolicySnapshot.id)
            .limit(batch_limit)
        )
        async with tenant_context(tenant_name):
            database = await get_database()
            async with database.async_session_factory() as session, session.begin():
                result = await session.execute(
                    sa.delete(RuntimeScopePolicySnapshot)
                    .where(RuntimeScopePolicySnapshot.id.in_(expired_ids))
                    .execution_options(synchronize_session=False)
                )
                # Snapshots cascade FROM a family, so an emptied family outlives
                # its rows. Retire expired families with nothing left pointing at
                # them, bounded by the same batch limit.
                await session.execute(
                    sa.text(
                        """
                        DELETE FROM runtime_session_generations AS family
                        WHERE (family.principal_key, family.session_family) IN (
                            SELECT candidate.principal_key, candidate.session_family
                            FROM runtime_session_generations AS candidate
                            WHERE candidate.expires_at < :cutoff
                              AND NOT EXISTS (
                                  SELECT 1 FROM runtime_session_snapshots AS snapshot
                                  WHERE snapshot.principal_key = candidate.principal_key
                                    AND snapshot.session_family = candidate.session_family
                              )
                            ORDER BY candidate.expires_at
                            LIMIT :batch_limit
                        )
                        """
                    ),
                    {"cutoff": cutoff, "batch_limit": batch_limit},
                )
        return int(result.rowcount or 0)
