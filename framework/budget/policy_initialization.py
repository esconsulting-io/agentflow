"""Persist composition defaults without repairing or resetting financial state."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import ensure_budget_policy_in_session


class BudgetPolicyInitializationConflict(RuntimeError):
    """Retained state cannot safely be initialized from composition defaults."""


@dataclass(frozen=True, slots=True)
class BudgetPolicyInitializationResult:
    policy_id: str
    status: Literal["created", "existing"]


async def initialize_budget_policies_in_session(
    session: AsyncSession,
    defaults: tuple[tuple[str, BudgetPolicyDocument], ...],
) -> tuple[BudgetPolicyInitializationResult, ...]:
    """Initialize registered templates atomically; the tenant caller owns commit.

    Two batched reads/locks plus three statements per absent template (four for
    the built-in saved cap). No account enumeration, history replay or Redis I/O.
    Locks are tenant-database-local and acquired in key order across replicas.
    """
    documents = dict(defaults)
    if len(documents) != len(defaults):
        raise ValueError("budget policy defaults must contain unique template IDs")
    for policy_id, document in defaults:
        if not policy_id or policy_id != policy_id.strip() or len(policy_id) > 128:
            raise ValueError("budget policy template ID must be an exact string of at most 128 characters")
        documents[policy_id] = BudgetPolicyDocument.model_validate(document.model_dump())
    if not documents:
        return ()
    params = {"policy_ids": sorted(documents)}
    await session.execute(
        text("""
            SELECT pg_advisory_xact_lock(lock_key)
            FROM (
                SELECT DISTINCT hashtextextended('budget-policy-init:' || policy_id, 0) AS lock_key
                FROM unnest(CAST(:policy_ids AS text[])) AS policy_id
                ORDER BY lock_key
            ) locks
        """),
        params,
    )
    # A separate statement after waiting sees the preceding initializer's commit.
    rows = (
        (
            await session.execute(
                text("""
            SELECT requested.policy_id, active.active_version, version.policy_document, version.policy_digest,
                   EXISTS (SELECT 1 FROM budget_policy_versions history
                           WHERE history.policy_id = requested.policy_id) AS has_versions,
                   EXISTS (SELECT 1 FROM funder_authorities authority
                           WHERE authority.policy_template_id = requested.policy_id) AS has_authority
            FROM unnest(CAST(:policy_ids AS text[])) AS requested(policy_id)
            LEFT JOIN budget_policy_active active ON active.policy_id = requested.policy_id
            LEFT JOIN budget_policy_versions version
              ON version.policy_id = active.policy_id AND version.version = active.active_version
            ORDER BY requested.policy_id
        """),
                params,
            )
        )
        .mappings()
        .all()
    )
    outcomes: list[BudgetPolicyInitializationResult] = []
    for row in rows:
        policy_id = row["policy_id"]
        if row["active_version"] is not None:
            try:
                BudgetPolicyDocument.model_validate(row["policy_document"])
            except ValueError as exc:
                raise BudgetPolicyInitializationConflict(f"Invalid active budget policy {policy_id!r}") from exc
            # Hash the persisted document, not a reserialized model with newly
            # defaulted fields: migration-created policies retain their digest.
            serialized = json.dumps(row["policy_document"], sort_keys=True, separators=(",", ":"))
            if hashlib.sha256(serialized.encode()).hexdigest() != row["policy_digest"]:
                raise BudgetPolicyInitializationConflict(f"Budget policy digest mismatch for {policy_id!r}")
            outcomes.append(BudgetPolicyInitializationResult(policy_id, "existing"))
        elif row["has_versions"] or row["has_authority"]:
            raise BudgetPolicyInitializationConflict(
                f"Missing active budget policy {policy_id!r} with retained evidence"
            )
        else:
            await ensure_budget_policy_in_session(session, policy_id=policy_id, default_document=documents[policy_id])
            outcomes.append(BudgetPolicyInitializationResult(policy_id, "created"))
    return tuple(outcomes)
