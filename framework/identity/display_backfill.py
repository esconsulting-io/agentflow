"""Bounded backfill from retained initial authentication observations."""

from datetime import timezone
from uuid import UUID

from pydantic import ValidationError
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.identity.display import ProfileObservation, record_profiles
from framework.identity.principal import parse_canonical_principal_id


async def backfill_profile_page(
    session: AsyncSession,
    *,
    tenant_name: str,
    source: str,
    after: UUID | None = None,
    limit: int = 500,
) -> tuple[UUID | None, int]:
    """The caller commits each page and checkpoints its last immutable source ID."""
    # Ledger actor labels can name a delegated service rather than the human.
    # Refreshed snapshots also copy an old profile without observing it again.
    # Only the initial generation proves when this principal profile was seen.
    if source != "runtime_session_snapshots":
        raise ValueError("Unsupported principal profile backfill source")
    if not 1 <= limit <= 5000:
        raise ValueError("Profile backfill limit must be between 1 and 5000")
    rows = (
        (
            await session.execute(
                sa.text("""
        SELECT id, created_at, principal_id, canonical_partition_key, context_document
        FROM runtime_session_snapshots
        WHERE tenant_name = :tenant AND generation = 1
          AND (CAST(:after AS uuid) IS NULL OR id > CAST(:after AS uuid))
        ORDER BY id LIMIT :limit
    """),
                {"tenant": tenant_name, "after": after, "limit": limit},
            )
        )
        .mappings()
        .all()
    )
    observations = []
    for row in rows:
        observed_at = row["created_at"]
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        document = row["context_document"]
        try:
            identity = parse_canonical_principal_id(row["principal_id"])
            runtime_principal = document["runtime"]["principal"]
            if (
                runtime_principal["provider"],
                runtime_principal["issuer"].rstrip("/"),
                runtime_principal["subject"],
                {"user": "human", "admin": "human", "machine": "service", "service": "service"}.get(
                    runtime_principal["principalType"]
                ),
            ) != (identity.provider, identity.issuer, identity.subject, identity.kind):
                continue
            if runtime_principal.get("displayName") != document["name"]:
                continue
            observations.append(
                ProfileObservation(
                    tenant_name=tenant_name,
                    principal_id=identity.user_id,
                    scope_partition_key=row["canonical_partition_key"],
                    display_name=document["name"],
                    source="historical_snapshot",
                    observed_at=observed_at,
                )
            )
        except (KeyError, TypeError, AttributeError, ValueError, ValidationError):
            # Missing/ambiguous historical evidence stays unresolved.
            continue
    await record_profiles(session, observations)
    return (rows[-1]["id"] if rows else None), len(observations)
