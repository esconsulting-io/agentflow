"""PostgreSQL-authoritative opaque runtime session generations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import Any
import uuid

import sqlalchemy as sa

from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.identity.plugin_adapter import plugin_principal_type
from agentflow_core.identity.principal import AuthenticatedPrincipal


class RuntimeSessionReplayError(RuntimeError):
    """The token generation is stale, unknown, expired, or mismatched."""


@dataclass(frozen=True, slots=True)
class RuntimeSessionSnapshot:
    snapshot_id: uuid.UUID
    session_family: uuid.UUID
    generation: int
    context_digest: str
    context_document: dict[str, Any]
    canonical_partition_key: str = ""
    policy_revision: uuid.UUID | None = None
    policy_digest: str = ""


def runtime_principal_key(*, provider: str, issuer: str, subject: str) -> str:
    payload = json.dumps([provider, issuer, subject], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def runtime_context_digest(document: dict[str, Any]) -> str:
    payload = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _runtime_document(context_document: dict[str, Any]) -> dict[str, Any]:
    runtime = context_document.get("runtime")
    if not isinstance(runtime, dict):
        raise ValueError("Runtime session snapshot requires a runtime object.")
    return runtime


def _scope_members(context_document: dict[str, Any]) -> tuple[tuple[int, str, str, str], ...]:
    scope_path = _runtime_document(context_document).get("scopePath")
    if not isinstance(scope_path, list):
        raise ValueError("Runtime session snapshot requires a scopePath array.")
    members: list[tuple[int, str, str, str]] = []
    for position, raw_scope in enumerate(scope_path):
        if not isinstance(raw_scope, dict):
            raise ValueError("Runtime session scopePath members must be objects.")
        provider = raw_scope.get("provider")
        scope_type = raw_scope.get("scopeType")
        scope_id = raw_scope.get("scopeId")
        stripped = [
            value.strip() for value in (provider, scope_type, scope_id) if isinstance(value, str) and value.strip()
        ]
        if len(stripped) != 3:
            raise ValueError("Runtime session scopePath members require provider, scopeType, and scopeId.")
        members.append((position, stripped[0], stripped[1], stripped[2]))
    return tuple(members)


async def issue_runtime_snapshot_in_session(
    session: Any,
    *,
    principal_key: str,
    session_family: uuid.UUID,
    context_document: dict[str, Any],
    expires_at: datetime,
    tenant_name: str,
    principal_id: str,
    principal_type: str,
    provider: str,
    canonical_partition_key: str,
    policy_revision: uuid.UUID,
    policy_digest: str,
    scope_path: list[dict[str, Any]],
    resource_keys: list[str],
) -> RuntimeSessionSnapshot:
    """Atomically advance a family generation and persist its opaque snapshot."""

    generation_result = await session.execute(
        sa.text(
            """
            INSERT INTO runtime_session_generations (
                principal_key, session_family, generation, expires_at
            ) VALUES (
                :principal_key, :session_family, 1, :expires_at
            )
            ON CONFLICT (principal_key, session_family) DO UPDATE
            SET generation = runtime_session_generations.generation + 1,
                expires_at = EXCLUDED.expires_at,
                updated_at = now()
            RETURNING generation
            """
        ),
        {
            "principal_key": principal_key,
            "session_family": session_family,
            "expires_at": expires_at,
        },
    )
    generation = int(generation_result.scalar_one())
    snapshot_id = uuid.uuid4()
    digest = runtime_context_digest(context_document)
    scope_members = _scope_members(context_document)
    await session.execute(
        sa.text(
            """
            INSERT INTO runtime_session_snapshots (
                id, principal_key, session_family, generation,
                context_digest, context_document, expires_at,
                tenant_name, principal_id, principal_type, provider,
                canonical_partition_key, policy_revision, policy_digest,
                scope_path, resource_keys
            ) VALUES (
                :snapshot_id, :principal_key, :session_family, :generation,
                :context_digest, CAST(:context_document AS jsonb), :expires_at,
                :tenant_name, :principal_id, :principal_type, :provider,
                :canonical_partition_key, :policy_revision, :policy_digest,
                CAST(:scope_path AS jsonb), CAST(:resource_keys AS jsonb)
            )
            """
        ),
        {
            "snapshot_id": snapshot_id,
            "context_digest": digest,
            "context_document": json.dumps(context_document, sort_keys=True, separators=(",", ":")),
            "expires_at": expires_at,
            "principal_key": principal_key,
            "session_family": session_family,
            "generation": generation,
            "tenant_name": tenant_name,
            "principal_id": principal_id,
            "principal_type": principal_type,
            "provider": provider,
            "canonical_partition_key": canonical_partition_key,
            "policy_revision": policy_revision,
            "policy_digest": policy_digest,
            "scope_path": json.dumps(scope_path, separators=(",", ":")),
            "resource_keys": json.dumps(resource_keys, separators=(",", ":")),
        },
    )
    if scope_members:
        await session.execute(
            sa.text(
                """
                INSERT INTO runtime_session_scope_members (
                    snapshot_id, position, provider, scope_type, scope_id
                ) VALUES (
                    :snapshot_id, :position, :provider, :scope_type, :scope_id
                )
                """
            ),
            [
                {
                    "snapshot_id": snapshot_id,
                    "position": position,
                    "provider": provider,
                    "scope_type": scope_type,
                    "scope_id": scope_id,
                }
                for position, provider, scope_type, scope_id in scope_members
            ],
        )
    return RuntimeSessionSnapshot(
        snapshot_id,
        session_family,
        generation,
        digest,
        context_document,
        canonical_partition_key=canonical_partition_key,
        policy_revision=policy_revision,
        policy_digest=policy_digest,
    )


async def revoke_runtime_snapshots_for_scope_in_session(
    session: Any,
    *,
    provider: str,
    scope_type: str,
    scope_id: str,
) -> None:
    """Revoke snapshots whose normalized ancestry contains the changed scope."""

    statement = sa.text(
        """
            UPDATE runtime_session_snapshots AS snapshot
            SET revoked_at = now()
            WHERE snapshot.revoked_at IS NULL
              AND EXISTS (
                  SELECT 1
                  FROM runtime_session_scope_members AS member
                  WHERE member.snapshot_id = snapshot.id
                    AND member.provider = :provider
                    AND member.scope_type = :scope_type
                    AND member.scope_id = :scope_id
              )
            """
    ).bindparams(provider=provider, scope_type=scope_type, scope_id=scope_id)
    await session.execute(
        statement,
    )


async def load_runtime_snapshot_in_session(
    session: Any,
    *,
    snapshot_id: uuid.UUID,
    principal_key: str,
    session_family: uuid.UUID,
    generation: int,
    context_digest: str,
    tenant_name: str,
    principal_id: str,
    principal_type: str,
    expected_provider: str,
) -> RuntimeSessionSnapshot:
    """Load a session only when both its generation and its policy still bind.

    The family generation rejects rotated or replayed tokens. The policy fence
    is revocation: an admin mutation stamps revoked_at on every affected
    snapshot, so a session whose scoped policy changed is refused here. The
    token carries no policy values of its own to compare against - the row is
    the authority.
    """

    result = await session.execute(
        sa.text(
            """
            SELECT snapshot.context_document, snapshot.context_digest,
                   snapshot.canonical_partition_key, snapshot.policy_revision,
                   snapshot.policy_digest
            FROM runtime_session_snapshots AS snapshot
            JOIN runtime_session_generations AS family
              ON family.principal_key = snapshot.principal_key
             AND family.session_family = snapshot.session_family
            WHERE snapshot.id = :snapshot_id
              AND snapshot.principal_key = :principal_key
              AND snapshot.session_family = :session_family
              AND snapshot.generation = :generation
              AND family.generation = :generation
              AND snapshot.context_digest = :context_digest
              AND snapshot.tenant_name = :tenant_name
              AND snapshot.principal_id = :principal_id
              AND snapshot.principal_type = :principal_type
              AND snapshot.provider = :expected_provider
              AND snapshot.revoked_at IS NULL
              AND snapshot.expires_at > now()
              AND family.expires_at > now()
            """
        ),
        {
            "snapshot_id": snapshot_id,
            "principal_key": principal_key,
            "session_family": session_family,
            "generation": generation,
            "context_digest": context_digest,
            "tenant_name": tenant_name,
            "principal_id": principal_id,
            "principal_type": principal_type,
            "expected_provider": expected_provider,
        },
    )
    row = result.mappings().one_or_none()
    if row is None:
        raise RuntimeSessionReplayError("Runtime session is stale or unavailable")
    document = row["context_document"]
    if not isinstance(document, dict) or runtime_context_digest(document) != context_digest:
        raise RuntimeSessionReplayError("Runtime session snapshot digest is invalid")
    return RuntimeSessionSnapshot(
        snapshot_id,
        session_family,
        generation,
        context_digest,
        document,
        canonical_partition_key=row["canonical_partition_key"],
        policy_revision=row["policy_revision"],
        policy_digest=row["policy_digest"],
    )


async def revalidate_runtime_principal_in_session(
    session: Any,
    *,
    principal: AuthenticatedPrincipal,
) -> RuntimeSessionSnapshot:
    """Revalidate the live opaque generation at an internal execution boundary."""

    if not principal.is_runtime_session:
        raise RuntimeSessionReplayError("A live runtime session is required")
    claims = principal.token_claims
    identity = principal.identity
    try:
        snapshot_id = uuid.UUID(str(claims["snapshot_id"]))
        session_family = uuid.UUID(str(claims["session_family"]))
        generation = int(claims["generation"])
        context_digest = str(claims["context_digest"])
        if generation < 1 or len(context_digest) != 64:
            raise ValueError("invalid runtime session binding")
        principal_key = runtime_principal_key(
            provider=str(identity.provider),
            issuer=str(identity.issuer),
            subject=str(identity.subject),
        )
        tenant_name = str(principal.tenant_name)
        principal_id = str(identity.user_id)
        principal_type = plugin_principal_type(principal.principal_kind)
        expected_provider = str(claims["principal_provider"])
        if (
            not tenant_name
            or tenant_name != tenant_name.strip()
            or not principal_id
            or principal_id != principal_id.strip()
            or not expected_provider
            or expected_provider != expected_provider.strip()
        ):
            raise ValueError("invalid runtime session principal binding")
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeSessionReplayError("Runtime session binding is invalid") from exc
    return await load_runtime_snapshot_in_session(
        session,
        snapshot_id=snapshot_id,
        principal_key=principal_key,
        session_family=session_family,
        generation=generation,
        context_digest=context_digest,
        tenant_name=tenant_name,
        principal_id=principal_id,
        principal_type=principal_type,
        expected_provider=expected_provider,
    )


async def delete_expired_runtime_sessions_in_session(
    session: Any,
    *,
    batch_size: int = 500,
) -> tuple[int, int]:
    """Delete one bounded page of expired snapshots and unreferenced families."""

    if batch_size < 1 or batch_size > 5_000:
        raise ValueError("runtime session cleanup batch_size must be between 1 and 5000")
    snapshot_result = await session.execute(
        skip_locked_claim(
            """
            WITH expired AS (
                SELECT id
                FROM runtime_session_snapshots
                WHERE expires_at <= now()
                ORDER BY expires_at, id
                LIMIT :batch_size
                FOR UPDATE SKIP LOCKED
            )
            DELETE FROM runtime_session_snapshots snapshot
            USING expired
            WHERE snapshot.id = expired.id
            RETURNING snapshot.principal_key
            """
        ),
        {"batch_size": batch_size},
    )
    snapshots = len(snapshot_result.all())
    generation_result = await session.execute(
        skip_locked_claim(
            """
            WITH expired AS (
                SELECT principal_key, session_family
                FROM runtime_session_generations generation
                WHERE generation.expires_at <= now()
                  AND NOT EXISTS (
                      SELECT 1
                      FROM runtime_session_snapshots snapshot
                      WHERE snapshot.principal_key = generation.principal_key
                        AND snapshot.session_family = generation.session_family
                  )
                ORDER BY generation.expires_at, generation.principal_key, generation.session_family
                LIMIT :batch_size
                FOR UPDATE SKIP LOCKED
            )
            DELETE FROM runtime_session_generations generation
            USING expired
            WHERE generation.principal_key = expired.principal_key
              AND generation.session_family = expired.session_family
            RETURNING generation.principal_key
            """
        ),
        {"batch_size": batch_size},
    )
    return snapshots, len(generation_result.all())


__all__ = [
    "RuntimeSessionReplayError",
    "RuntimeSessionSnapshot",
    "delete_expired_runtime_sessions_in_session",
    "issue_runtime_snapshot_in_session",
    "load_runtime_snapshot_in_session",
    "revoke_runtime_snapshots_for_scope_in_session",
    "revalidate_runtime_principal_in_session",
    "runtime_context_digest",
    "runtime_principal_key",
]
