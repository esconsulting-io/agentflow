"""Immutable budget policy versions with optimistic active-pointer switching."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
import sqlalchemy as sa

from config.settings import LLM_BUDGET_PER_TENANT, LLM_BUDGET_PER_USER, LLM_BUDGET_PER_USER_ENABLED_DEFAULT
from framework.budget.audit import audit_budget_change
from framework.budget.policy import BudgetPolicyDocument


class BudgetPolicyConflictError(RuntimeError):
    """The active policy changed after an editor loaded it."""


class BudgetPolicyNotProvisionedError(RuntimeError):
    """The requested registered policy has not been provisioned yet."""


class BudgetCapOverride(BaseModel):
    """Known saved intent; a present null means an explicit reset to default."""

    monthly_budget_usd: Decimal | None = Field(ge=Decimal("0"), allow_inf_nan=False)

    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True, slots=True)
class ActiveBudgetPolicy:
    policy_id: str
    version: int
    lock_version: int
    digest: str
    document: BudgetPolicyDocument
    cap_override: BudgetCapOverride | None = None


def _serialize_budget_policy(document: BudgetPolicyDocument) -> str:
    return json.dumps(
        document.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    )


def budget_policy_digest(document: BudgetPolicyDocument) -> str:
    return hashlib.sha256(_serialize_budget_policy(document).encode()).hexdigest()


async def get_active_budget_policy_in_session(
    session: Any,
    *,
    policy_id: str,
) -> ActiveBudgetPolicy:
    """Read the current policy without mutating the chat hot path."""

    result = await session.execute(
        sa.text(
            """
            SELECT active.active_version, active.lock_version,
                   version.policy_digest, version.policy_document,
                   version.cap_override_known, version.cap_override_usd
            FROM budget_policy_active active
            JOIN budget_policy_versions version
              ON version.policy_id = active.policy_id
             AND version.version = active.active_version
            WHERE active.policy_id = :policy_id
            """
        ),
        {"policy_id": policy_id},
    )
    row = result.mappings().one_or_none()
    if row is None:
        raise BudgetPolicyNotProvisionedError(f"Active budget policy {policy_id!r} is not provisioned")
    return ActiveBudgetPolicy(
        policy_id=policy_id,
        version=int(row["active_version"]),
        lock_version=int(row["lock_version"]),
        digest=str(row["policy_digest"]),
        document=BudgetPolicyDocument.model_validate(row["policy_document"]),
        cap_override=(
            BudgetCapOverride(monthly_budget_usd=row["cap_override_usd"]) if row["cap_override_known"] else None
        ),
    )


async def ensure_budget_policy_in_session(
    session: Any,
    *,
    policy_id: str,
    default_document: BudgetPolicyDocument,
    created_by_user_id: str = "agentflow-system",
) -> ActiveBudgetPolicy:
    """Provision a registered template once during bootstrap or admin access."""

    # New templates start without an override; ON CONFLICT leaves historical
    # intent metadata untouched, including versions whose intent is unknown.
    serialized = _serialize_budget_policy(default_document)
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    await session.execute(
        sa.text(
            """
            INSERT INTO budget_policy_versions (
                policy_id, version, policy_document, policy_digest, created_by_user_id,
                cap_override_known, cap_override_usd
            ) VALUES (:policy_id, 1, CAST(:document AS jsonb), :digest, :updated_by, true, NULL)
            ON CONFLICT (policy_id, version) DO NOTHING
            """
        ),
        {
            "policy_id": policy_id,
            "document": serialized,
            "digest": digest,
            "updated_by": created_by_user_id,
        },
    )
    await session.execute(
        sa.text(
            """
            INSERT INTO budget_policy_active (policy_id, active_version, updated_by_user_id)
            VALUES (:policy_id, 1, :updated_by)
            ON CONFLICT (policy_id) DO NOTHING
            """
        ),
        {"policy_id": policy_id, "updated_by": created_by_user_id},
    )
    return await get_active_budget_policy_in_session(session, policy_id=policy_id)


async def append_budget_policy_version_in_session(
    session: Any,
    *,
    policy_id: str,
    document: BudgetPolicyDocument,
    expected_lock_version: int,
    updated_by_user_id: str,
    request_id: str | None = None,
    reason: str = "Administrative budget policy update",
    cap_override: BudgetCapOverride | None = None,
) -> ActiveBudgetPolicy:
    """Append and activate one version while rejecting stale editors."""

    if not policy_id or policy_id != policy_id.strip():
        raise ValueError("policy_id must be a normalized non-empty string")
    if expected_lock_version <= 0:
        raise ValueError("expected_lock_version must be positive")
    from framework.budget.policy import (  # noqa: PLC0415  # LAYER-1: cycle via framework.budget.policy
        require_single_funder_policy,
    )

    try:
        require_single_funder_policy(document)
    except ValueError as exc:
        raise BudgetPolicyConflictError(str(exc)) from exc
    current = await _lock_active_policy_pointer(
        session, policy_id=policy_id, expected_lock_version=expected_lock_version
    )
    # Read the version only after the pointer lock. A joined FOR UPDATE can
    # lose its row during PostgreSQL's concurrent-update recheck when the
    # competing editor changes active_version while this statement waits.
    locked = await get_active_budget_policy_in_session(session, policy_id=policy_id)
    current = {
        **current,
        "policy_digest": locked.digest,
        "policy_document": locked.document.model_dump(mode="json"),
    }
    if (
        cap_override is not None
        and cap_override.monthly_budget_usd is not None
        and cap_override.monthly_budget_usd != document.monthly_cap_usd
    ):
        raise ValueError("Saved cap override must match the policy monthly cap")
    if cap_override is None and locked.document.monthly_cap_usd == document.monthly_cap_usd:
        cap_override = locked.cap_override
    digest = budget_policy_digest(document)
    if str(current["policy_digest"]) == digest and cap_override == locked.cap_override:
        return ActiveBudgetPolicy(
            policy_id=policy_id,
            version=int(current["active_version"]),
            lock_version=int(current["lock_version"]),
            digest=digest,
            document=BudgetPolicyDocument.model_validate(current["policy_document"]),
            cap_override=cap_override,
        )
    next_version = int(current["active_version"]) + 1
    next_lock = await _insert_and_activate_policy_version(
        session,
        policy_id=policy_id,
        next_version=next_version,
        document=document,
        digest=digest,
        updated_by_user_id=updated_by_user_id,
        cap_override=cap_override,
        expected_lock_version=expected_lock_version,
    )
    if locked.document.monthly_cap_usd != document.monthly_cap_usd:
        await _prepare_template_cap_changes(
            session, policy_id=policy_id, document=document, updated_by_user_id=updated_by_user_id, reason=reason
        )
    await audit_budget_change(
        session,
        resource_type="policy_template",
        resource_id=policy_id,
        actor_id=updated_by_user_id,
        request_id=request_id,
        reason=reason,
        old_value={
            **current["policy_document"],
            "cap_override": locked.cap_override.model_dump(mode="json") if locked.cap_override is not None else None,
        },
        new_value={
            **document.model_dump(mode="json"),
            "cap_override": cap_override.model_dump(mode="json") if cap_override is not None else None,
        },
    )
    return ActiveBudgetPolicy(
        policy_id=policy_id,
        version=next_version,
        lock_version=int(next_lock),
        digest=digest,
        document=document,
        cap_override=cap_override,
    )


async def _lock_active_policy_pointer(session: Any, *, policy_id: str, expected_lock_version: int) -> Any:
    """Lock the active pointer row and reject a stale editor's lock version."""
    current = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT active.active_version, active.lock_version
                    FROM budget_policy_active active
                    WHERE active.policy_id = :policy_id
                    FOR UPDATE OF active
                    """
                ),
                {"policy_id": policy_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if current is None:
        raise BudgetPolicyNotProvisionedError(f"Active budget policy {policy_id!r} is not provisioned")
    if int(current["lock_version"]) != expected_lock_version:
        raise BudgetPolicyConflictError("Budget policy changed; reload before saving")
    return current


async def _insert_and_activate_policy_version(
    session: Any,
    *,
    policy_id: str,
    next_version: int,
    document: BudgetPolicyDocument,
    digest: str,
    updated_by_user_id: str,
    cap_override: BudgetCapOverride | None,
    expected_lock_version: int,
) -> Any:
    """Insert the next immutable version and swing the active pointer to it; return the new lock version."""
    await session.execute(
        sa.text(
            """
            INSERT INTO budget_policy_versions (
                policy_id, version, policy_document, policy_digest, created_by_user_id,
                cap_override_known, cap_override_usd
            ) VALUES (:policy_id, :version, CAST(:document AS jsonb), :digest, :updated_by,
                      :cap_override_known, :cap_override)
            """
        ),
        {
            "policy_id": policy_id,
            "version": next_version,
            "document": _serialize_budget_policy(document),
            "digest": digest,
            "updated_by": updated_by_user_id,
            "cap_override_known": cap_override is not None,
            "cap_override": cap_override.monthly_budget_usd if cap_override is not None else None,
        },
    )
    next_lock = await session.scalar(
        sa.text(
            """
            UPDATE budget_policy_active
            SET active_version = :version,
                lock_version = lock_version + 1,
                updated_by_user_id = :updated_by,
                updated_at = now()
            WHERE policy_id = :policy_id AND lock_version = :expected_lock_version
            RETURNING lock_version
            """
        ),
        {
            "policy_id": policy_id,
            "version": next_version,
            "updated_by": updated_by_user_id,
            "expected_lock_version": expected_lock_version,
        },
    )
    if next_lock is None:
        raise BudgetPolicyConflictError("Budget policy changed; reload before saving")
    return next_lock


async def _prepare_template_cap_changes(
    session: Any,
    *,
    policy_id: str,
    document: BudgetPolicyDocument,
    updated_by_user_id: str,
    reason: str,
) -> None:
    from framework.budget.funder_authority import (  # noqa: PLC0415  # LAYER-1: cycle via framework.budget.funder_authority
        AuthorityUnavailable,
    )
    from framework.budget.funder_policy_changes import (  # noqa: PLC0415  # LAYER-1: cycle via framework.budget.funder_policy_changes
        prepare_template_cap_changes_in_session,
    )

    try:
        await prepare_template_cap_changes_in_session(
            session,
            policy_id=policy_id,
            cap_usd=document.monthly_cap_usd,
            actor=updated_by_user_id,
            reason=reason,
        )
    except AuthorityUnavailable as exc:
        raise BudgetPolicyConflictError(str(exc)) from exc


async def merge_budget_policy_in_session(
    session: Any,
    *,
    policy_id: str,
    update: Callable[[BudgetPolicyDocument], BudgetPolicyDocument],
    updated_by_user_id: str,
    request_id: str | None = None,
    reason: str = "Administrative budget policy update",
    cap_override: BudgetCapOverride | None = None,
) -> ActiveBudgetPolicy:
    """Serialize a field-level merge so unrelated settings cannot be lost."""

    active = await get_active_budget_policy_in_session(session, policy_id=policy_id)
    document = update(active.document)
    if not isinstance(document, BudgetPolicyDocument):
        raise TypeError("budget policy merge must return BudgetPolicyDocument")
    return await append_budget_policy_version_in_session(
        session,
        policy_id=policy_id,
        document=document,
        expected_lock_version=active.lock_version,
        updated_by_user_id=updated_by_user_id,
        request_id=request_id,
        reason=reason,
        cap_override=cap_override,
    )


def registered_budget_policy_default(policy_id: str) -> BudgetPolicyDocument:
    """Resolve a core or extension template without customer-specific logic."""

    from framework.extensions.budget_context import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.budget_context
        get_budget_policy_template_default,
    )

    registered = get_budget_policy_template_default(policy_id)
    if registered is not None:
        return registered
    if policy_id != "default":
        raise ValueError(f"Budget policy template {policy_id!r} is not registered")
    return BudgetPolicyDocument(
        # Decimal(str(float)) is the value pydantic's float-to-Decimal validation produced from the float.
        monthly_cap_usd=Decimal(str(LLM_BUDGET_PER_TENANT)),
        user_budget_enabled=LLM_BUDGET_PER_USER_ENABLED_DEFAULT,
        user_monthly_cap_usd=(Decimal(str(LLM_BUDGET_PER_USER)) if LLM_BUDGET_PER_USER_ENABLED_DEFAULT else None),
    )


__all__ = [
    "ActiveBudgetPolicy",
    "BudgetCapOverride",
    "BudgetPolicyConflictError",
    "BudgetPolicyNotProvisionedError",
    "append_budget_policy_version_in_session",
    "budget_policy_digest",
    "ensure_budget_policy_in_session",
    "get_active_budget_policy_in_session",
    "merge_budget_policy_in_session",
    "registered_budget_policy_default",
]
