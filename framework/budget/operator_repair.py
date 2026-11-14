"""Bounded read-only inventory and explicit single-target financial repair.

Context files are manifests, not credentials. Stored hashes are lookup keys,
not a source of scope identity. Only loaded extension funding definitions and
saved policy/owner documents can authorize the selected financial context.
"""

import asyncio
import base64
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
import uuid

import sqlalchemy as sa

from config import settings as config
from framework.billing.canonical_json import canonical_json_digest
from framework.budget.context import BudgetContext
from framework.budget.contributed_context import (
    resolve_budget_primary_context,
    resolve_scoped_budget_funding,
    snapshot_budget_policy_defaults,
)
from framework.budget.funder_authority import FunderFence, FunderRedisAuthority
from framework.budget.funder_cutover import cutover_funder, legacy_snapshot_in_session
from framework.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row
from framework.budget.funder_enrollment import resolve_tenant_budget_context
from framework.budget.funder_rebuild import _operator_text, rebuild_funder, require_recovery_role
from framework.budget.funder_reconciliation import RECONCILIATION_ACTOR
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key, require_sha256_digest
from framework.budget.initialization_status import inspect_budget_initialization, inspect_initialization_row
from framework.budget.policy_initialization import initialize_budget_policies_in_session
from framework.budget.policy_store import get_active_budget_policy_in_session
from framework.database.connection import get_current_tenant, validate_tenant_name
from framework.extensions.budget_context import ScopedBudgetFundingDefinition
from framework.plugins.contracts import AuthPrincipal, ScopeOption, ScopePath, ScopeRef
from framework.plugins.registry import DEFAULT_PROVIDER_ID


class RepairRefused(RuntimeError):
    """Safe refusal with a public reason code, never raw configuration."""


@dataclass(frozen=True, slots=True)
class InventoryTarget:
    tenant: str
    environment: str
    period: date

    def __post_init__(self) -> None:
        validate_tenant_name(self.tenant)
        shard = TenantShardIdentity.from_tenant_database(environment=self.environment, tenant_database=self.tenant)
        if self.tenant != self.tenant.strip().lower() or self.environment != shard.environment:
            raise ValueError("Target tenant and environment must be exact normalized identities")
        if type(self.period) is not date or self.period.day != 1:
            raise ValueError("Target period must be a UTC month-start date")

    @property
    def shard(self) -> TenantShardIdentity:
        return TenantShardIdentity.from_tenant_database(environment=self.environment, tenant_database=self.tenant)

    def payload(self) -> dict[str, str]:
        return {"tenant": self.tenant, "environment": self.environment, "period": self.period.isoformat()}

    def verify_binding(self) -> None:
        if get_current_tenant() != self.tenant or self.environment != config.settings.ENVIRONMENT:
            raise RepairRefused("target_binding_mismatch")


def encode_cursor(target: InventoryTarget, after: str) -> str:
    require_sha256_digest(after, field_name="cursor subject")
    raw = json.dumps({"schema_version": 1, **target.payload(), "after": after}, sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(target: InventoryTarget, cursor: str | None) -> str:
    if cursor is None:
        return ""
    try:
        if len(cursor) > 1024:
            raise ValueError("oversized cursor")
        payload = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(payload, dict) or set(payload) != {
            "schema_version",
            "tenant",
            "environment",
            "period",
            "after",
        }:
            raise ValueError("invalid cursor schema")
        after = payload["after"]
        if type(after) is not str or type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
            raise ValueError("invalid cursor values")
        if {key: payload[key] for key in target.payload()} != target.payload():
            raise ValueError("cursor target differs")
        return require_sha256_digest(after, field_name="cursor subject")
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid cursor for this exact target") from exc


def load_context_file(path: Path) -> BudgetContext:
    """Read one bounded manifest; reject coercion/whitespace at the CLI boundary."""
    with path.open("rb") as file:
        raw = file.read(32769)
    if len(raw) > 32768:
        raise ValueError("Context file exceeds 32 KiB")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        document: dict[str, Any] = {}
        for key, value in pairs:
            if key in document:
                raise ValueError("Context file contains a duplicate field")
            document[key] = value
        return document

    document = json.loads(raw, object_pairs_hook=unique_object)

    def exact_strings(value: Any) -> None:
        if isinstance(value, str) and value != value.strip():
            raise ValueError("Context strings must be exact")
        if isinstance(value, dict):
            for item in value.values():
                exact_strings(item)
        elif isinstance(value, list):
            for item in value:
                exact_strings(item)

    exact_strings(document)
    context = BudgetContext.model_validate(document)
    # Pydantic's shared context quantizes money; operator manifests must not.
    for key in ("allowanceOverrideUsd", "allowance_override_usd"):
        if key in document and document[key] is not None:
            value = document[key]
            if type(value) is not str or Decimal(value) != context.allowance_override_usd:
                raise ValueError("Context allowance must be an exact decimal string")
    return context


async def verify_database_binding(sessions: SessionFactory, target: InventoryTarget) -> None:
    target.verify_binding()
    async with asyncio.timeout(10), sessions() as session:
        await session.execute(sa.text("SET TRANSACTION READ ONLY"))
        await session.execute(sa.text("SELECT set_config('statement_timeout','5s',true)"))
        if await session.scalar(sa.text("SELECT current_database()")) != target.tenant:
            raise RepairRefused("database_binding_mismatch")


def _scope(row: Mapping[str, Any]) -> ScopeRef | None:
    parts = (row["cap_scope_provider"], row["cap_scope_type"], row["cap_scope_id"])
    if all(part is None for part in parts):
        return None
    if not all(type(part) is str and part and part == part.strip() for part in parts):
        raise RepairRefused("context_unverifiable")
    return ScopeRef(provider=parts[0], scope_type=parts[1], scope_id=parts[2])


def _funding_definition(scope: ScopeRef, document: Any) -> ScopedBudgetFundingDefinition:
    if not isinstance(document, dict) or not isinstance(document.get("budget", {}), dict):
        raise RepairRefused("context_unverifiable")
    try:
        return resolve_scoped_budget_funding(scope=scope, document=document.get("budget", {}))
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        raise RepairRefused("context_unverifiable") from exc


def _context_from_owner(row: Mapping[str, Any], primary: BudgetContext) -> BudgetContext:
    scope = _scope(row)
    if row["subject_key"] == canonical_budget_subject_key(primary) and scope is None:
        return primary
    if scope is None or row["owner_document"] is None:
        raise RepairRefused("context_unverifiable")
    definition = _funding_definition(scope, row["owner_document"])
    matching = [
        subject
        for subject in definition.subjects
        if canonical_budget_subject_key(BudgetContext(provider=scope.provider, funderSubject=subject))
        == row["subject_key"]
    ]
    if len(matching) != 1 or definition.policy_template_id != row["policy_template_id"]:
        raise RepairRefused("context_mismatch")
    cap = definition.allowance_override_usd
    return BudgetContext(
        provider=scope.provider,
        funderSubject=matching[0],
        policyTemplateId=definition.policy_template_id,
        overridePath=(scope,),
        allowanceOverrideScope=scope if cap is not None else None,
        allowanceOverrideUsd=cap,
        allowanceSourceVersion=str(row["owner_version"]) if cap is not None else None,
    )


async def _read_page(
    sessions: SessionFactory,
    target: InventoryTarget,
    primary: BudgetContext,
    *,
    subject: str | None,
    limit: int,
    after: str,
) -> tuple[list[dict[str, Any]], bool]:
    """One keyset query and one batched policy query, independent of page size."""
    async with asyncio.timeout(10), sessions() as session:
        await session.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await session.execute(sa.text("SELECT set_config('statement_timeout','5s',true)"))
        rows = (
            (
                await session.execute(
                    sa.text("""
            WITH subjects AS (
                SELECT :canonical AS subject_key
                UNION SELECT subject_key FROM funder_authorities WHERE period_start=:period
                UNION SELECT CAST(:subject AS text) WHERE CAST(:subject AS text) IS NOT NULL
            )
            SELECT requested.subject_key AS requested_subject, a.*,
                   r.actor AS run_actor, r.completed_at AS run_completed_at,
                   a.lease_until > clock_timestamp()+interval '5 seconds' AS lease_valid
            FROM subjects requested
            LEFT JOIN funder_authorities a ON a.subject_key=requested.subject_key AND a.period_start=:period
            LEFT JOIN funder_rebuild_runs r ON r.run_id=a.lease_token
                AND r.generation=a.generation AND r.subject_key=a.subject_key AND r.period_start=a.period_start
            WHERE (:subject IS NULL OR requested.subject_key=:subject) AND requested.subject_key>:after
            ORDER BY requested.subject_key LIMIT :limit
        """),
                    {
                        "canonical": canonical_budget_subject_key(primary),
                        "subject": subject,
                        "period": target.period,
                        "after": after,
                        "limit": limit + 1,
                    },
                )
            )
            .mappings()
            .all()
        )
        more = len(rows) > limit
        rows = [dict(row) for row in rows[:limit]]
        # Only saved local cap owners are inspected. No directory enumeration.
        owners = sorted(
            {
                (r["cap_scope_provider"], r["cap_scope_type"], r["cap_scope_id"])
                for r in rows
                if r["cap_scope_provider"] is not None
            }
        )
        owner_rows = []
        if owners:
            owner_rows = (
                (
                    await session.execute(
                        sa.text("""
                SELECT o.provider,o.scope_type,o.scope_id,o.override_document,o.lock_version
                FROM unnest(CAST(:providers AS text[]),CAST(:types AS text[]),CAST(:ids AS text[]))
                     requested(provider,scope_type,scope_id)
                JOIN scoped_config_overrides o USING(provider,scope_type,scope_id)
            """),
                        {
                            "providers": [o[0] for o in owners],
                            "types": [o[1] for o in owners],
                            "ids": [o[2] for o in owners],
                        },
                    )
                )
                .mappings()
                .all()
            )
        owner_map = {(o["provider"], o["scope_type"], o["scope_id"]): o for o in owner_rows}
        for row in rows:
            row["subject_key"] = row["requested_subject"]
            owner = owner_map.get((row["cap_scope_provider"], row["cap_scope_type"], row["cap_scope_id"]))
            row["owner_document"] = owner["override_document"] if owner else None
            row["owner_version"] = owner["lock_version"] if owner else None
            if row["status"] is None and row["subject_key"] == canonical_budget_subject_key(primary):
                row["policy_template_id"] = primary.policy_template_id
        policies = sorted({row["policy_template_id"] for row in rows if row["policy_template_id"] is not None})
        policy_rows = (
            (
                await session.execute(
                    sa.text("""
            SELECT requested.policy_id, p.active_version, v.policy_document, v.policy_digest AS document_digest,
                EXISTS(SELECT 1 FROM budget_policy_versions WHERE policy_id=requested.policy_id) AS has_versions,
                EXISTS(SELECT 1 FROM funder_authorities WHERE policy_template_id=requested.policy_id) AS has_authority
            FROM unnest(CAST(:policies AS text[])) requested(policy_id)
            LEFT JOIN budget_policy_active p USING(policy_id)
            LEFT JOIN budget_policy_versions v ON v.policy_id=p.policy_id AND v.version=p.active_version
        """),
                    {"policies": policies},
                )
            )
            .mappings()
            .all()
        )
        policy_map = {row["policy_id"]: row for row in policy_rows}
        for row in rows:
            if row["policy_template_id"] in policy_map:
                row.update(policy_map[row["policy_template_id"]])
    return rows, more


async def inventory_budget(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    target: InventoryTarget,
    *,
    subject: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    target.verify_binding()
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Inventory limit must be 1..100")
    if subject is not None:
        require_sha256_digest(subject, field_name="subject")
        if cursor is not None:
            raise ValueError("Exact subject and cursor are mutually exclusive")
    after = decode_cursor(target, cursor)
    primary = await resolve_tenant_budget_context()
    rows, more = await _read_page(sessions, target, primary, subject=subject, limit=limit, after=after)
    concurrency = asyncio.Semaphore(2)

    async def inspect(row: Mapping[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"subject": row["subject_key"], "diagnostic": None, "blocker": None}
        try:
            context = _context_from_owner(row, primary)
        except (RepairRefused, ValueError):
            result["blocker"] = "context_unverifiable"
            return result
        async with concurrency:
            status = await inspect_initialization_row(
                context=context,
                environment=target.environment,
                period_start=target.period,
                row=row,
                live_reader=authority.read,
            )
        result["diagnostic"] = {**asdict(status), "period_start": target.period.isoformat(), "ready": status.ready}
        # Emit the resumable run ID and allowlisted metadata, never raw owner/checkpoint documents.
        result["generation"] = str(row["generation"]) if row["generation"] else None
        result["resume_run_id"] = (
            str(row["lease_token"]) if not status.ready and row["run_actor"] and row["lease_valid"] else None
        )
        result["run_actor"] = row["run_actor"]
        result["lease_valid"] = bool(row["lease_valid"])
        return result

    items = await asyncio.gather(*(inspect(r) for r in rows))
    gaps = ["external_accounts_not_discovered"]
    if any(item["blocker"] for item in items):
        gaps.append("unverifiable_local_contexts")
    return {
        "schema_version": 1,
        "target": target.payload(),
        "contexts": items,
        "coverage_gaps": gaps,
        "next_cursor": encode_cursor(target, rows[-1]["subject_key"]) if more else None,
    }


async def _read_cap_owner(sessions: SessionFactory, scope: ScopeRef) -> dict[str, Any]:
    async with asyncio.timeout(10), sessions() as session:
        await session.execute(sa.text("SET TRANSACTION READ ONLY"))
        await session.execute(sa.text("SELECT set_config('statement_timeout','5s',true)"))
        document = await session.scalar(
            sa.text("""SELECT override_document FROM scoped_config_overrides
            WHERE provider=:provider AND scope_type=:type AND scope_id=:id"""),
            {"provider": scope.provider, "type": scope.scope_type, "id": scope.scope_id},
        )
    if document is None:
        raise RepairRefused("cap_owner_missing")
    if not isinstance(document, dict) or not isinstance(document.get("budget", {}), dict):
        raise RepairRefused("context_unverifiable")
    return document


async def _verified_context(
    sessions: SessionFactory,
    target: InventoryTarget,
    subject: str,
    supplied: BudgetContext | None,
) -> tuple[BudgetContext, Mapping[str, Any]]:
    primary = await resolve_tenant_budget_context()
    rows, _ = await _read_page(sessions, target, primary, subject=subject, limit=1, after="")
    row = rows[0]
    if supplied is None:
        row["verified_owner_digest"] = (
            canonical_json_digest(row["owner_document"]) if row["owner_document"] is not None else None
        )
        return _context_from_owner(row, primary), row
    if canonical_budget_subject_key(supplied) != subject:
        raise RepairRefused("context_subject_mismatch")
    scope = supplied.allowance_override_scope or (supplied.override_path[-1] if supplied.override_path else None)
    owner_before = canonical_json_digest(await _read_cap_owner(sessions, scope)) if scope else None
    # Re-resolve the exact supplied path through the loaded extension. Labels
    # convey no authority; only refs are replayed. Extensions own source versions.
    principal = AuthPrincipal(
        provider=DEFAULT_PROVIDER_ID,
        issuer="agentflow-budget-repair",
        subject="budget-repair",
        principal_type="service",
        tenant_name=target.tenant,
    )
    path = (
        ScopePath(segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_id) for ref in supplied.override_path))
        if supplied.override_path
        else None
    )
    resolved = await resolve_budget_primary_context(principal=principal, tenant_name=target.tenant, scope_path=path)
    fields = (
        "provider",
        "funder_subject",
        "policy_template_id",
        "override_path",
        "allowance_override_scope",
        "allowance_override_usd",
        "allowance_source_version",
    )
    for field in fields:
        actual, expected = getattr(resolved, field), getattr(supplied, field)
        if field == "funder_subject":
            actual, expected = actual.identity_key, expected.identity_key
        if actual != expected:
            raise RepairRefused("stale_or_unverified_context")
    if supplied.funder_subject.subject_type == "tenant" and supplied.funder_subject.subject_id != target.tenant:
        raise RepairRefused("context_tenant_mismatch")
    row["verified_owner_digest"] = owner_before
    if scope:
        document = await _read_cap_owner(sessions, scope)
        if canonical_json_digest(document) != owner_before:
            raise RepairRefused("stale_or_unverified_context")
        definition = _funding_definition(scope, document)
        if (
            supplied.funder_subject.identity_key not in {s.identity_key for s in definition.subjects}
            or definition.policy_template_id != supplied.policy_template_id
            or definition.allowance_override_usd != supplied.allowance_override_usd
        ):
            raise RepairRefused("cap_owner_mismatch")
    if row["status"] is not None:
        # A manifest cannot override retained authority ownership.
        retained = _context_from_owner(row, primary)
        if (
            retained.funder_subject.identity_key != supplied.funder_subject.identity_key
            or retained.policy_template_id != supplied.policy_template_id
            or retained.allowance_override_usd != supplied.allowance_override_usd
        ):
            raise RepairRefused("context_mismatch")
    return supplied, row


async def repair_budget(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    target: InventoryTarget,
    *,
    subject: str,
    actor: str,
    reason: str,
    context: BudgetContext | None = None,
    writers_quiesced: bool = False,
    resume_run_id: uuid.UUID | None = None,
    max_pages: int = 100,
) -> dict[str, Any]:
    """Recheck the exact target, then reuse policy init and retained recovery fences."""
    target.verify_binding()
    require_sha256_digest(subject, field_name="subject")
    _operator_text(actor)
    _operator_text(reason)
    if actor == RECONCILIATION_ACTOR:
        raise RepairRefused("reserved_worker_actor")
    if type(max_pages) is not int or not 1 <= max_pages <= 100:
        raise ValueError("Repair max-pages must be 1..100")
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
    selected, row = await _verified_context(sessions, target, subject, context)
    owner_digest = row["verified_owner_digest"]
    # Refresh authority and policy together in one read-only snapshot. The same
    # snapshot supplies both run ownership and the exact Redis fence inspected.
    rows, _ = await _read_page(sessions, target, selected, subject=subject, limit=1, after="")
    row = rows[0]
    row["verified_owner_digest"] = owner_digest
    status = await inspect_initialization_row(
        context=selected,
        environment=target.environment,
        period_start=target.period,
        row=row,
        live_reader=authority.read,
    )
    if resume_run_id is not None and (
        row["lease_token"] != resume_run_id or row["run_actor"] != actor or not row["lease_valid"]
    ):
        raise RepairRefused("resume_ownership_mismatch")
    if status.ready:
        return {"schema_version": 1, "target": {**target.payload(), "subject": subject}, "status": "no_op"}
    if status.reason not in {"policy_missing", "authority_absent", "authority_rebuilding", "live_unavailable"}:
        raise RepairRefused(status.reason)
    unscoped = selected.funder_subject.subject_type == "tenant"
    if row["status"] == "rebuilding" and row["lease_valid"] and resume_run_id is None:
        raise RepairRefused("resume_ownership_mismatch")
    if resume_run_id is not None and row["status"] is None:
        raise RepairRefused("resume_ownership_mismatch")
    if row["status"] is None and writers_quiesced is not True:
        raise RepairRefused("legacy_writers_not_quiesced")
    # Check retained evidence before even initializing absent policies. The
    # existing cutover repeats this check with legacy writers/table locks held.
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        await legacy_snapshot_in_session(
            session, tenant=target.tenant, subject=subject, period=target.period, include_unscoped=unscoped
        )
        pending = await session.scalar(
            sa.text("""SELECT EXISTS(SELECT 1 FROM persistence_outbox
            WHERE handler='record_llm_usage' AND (usage_budget_subject_key=:subject
            OR (:unscoped AND usage_budget_subject_key IS NULL)))"""),
            {"subject": subject, "unscoped": unscoped},
        )
        if pending:
            raise RepairRefused("pending_accounting")
    default = dict(snapshot_budget_policy_defaults()).get(selected.policy_template_id)
    if status.policy_state == "missing":
        if default is None:
            raise RepairRefused("policy_template_unregistered")
        async with bounded_session(sessions) as session:
            await require_recovery_role(session)
            await initialize_budget_policies_in_session(session, ((selected.policy_template_id, default),))
            await session.commit()
    # A separate current-policy read closes the inspection-to-apply gap. Cutover
    # additionally locks and revalidates the policy and scope document itself.
    async with bounded_session(sessions) as session:
        policy = await get_active_budget_policy_in_session(session, policy_id=selected.policy_template_id)
    if row["status"] is None:
        cap = (
            selected.allowance_override_usd
            if selected.allowance_override_usd is not None
            else policy.document.monthly_cap_usd
        )
        fence = FunderFence(target.shard, subject, target.period, uuid.uuid4(), policy.digest, cap)
        fence = await cutover_funder(
            sessions,
            authority,
            fence,
            actor=actor,
            reason=reason,
            writers_quiesced=writers_quiesced,
            include_unscoped=unscoped,
            unscoped_provider=selected.provider if unscoped else None,
            policy_template_id=selected.policy_template_id,
            has_cap_override=selected.allowance_override_usd is not None,
            cap_scope=selected.allowance_override_scope
            or (selected.override_path[-1] if selected.override_path else None),
            max_pages=max_pages,
            expected_cap_owner_digest=row["verified_owner_digest"],
        )
    else:
        fence = await rebuild_funder(
            sessions,
            authority,
            fence_from_row(row),
            actor=actor,
            reason=reason,
            resume_run_id=resume_run_id,
            max_pages=max_pages,
            expected_context=selected,
            expected_cap_owner_digest=row["verified_owner_digest"],
        )
    # Verified completion is distinct from checkpointing. Never report ready
    # solely because the recovery engine returned a durable generation.
    final = await inspect_budget_initialization(
        sessions,
        context=selected,
        environment=target.environment,
        period_start=target.period,
        live_reader=authority.read,
    )
    if not final.ready:
        raise RepairRefused("completion_not_verified")
    state = await authority.read(fence)
    return {
        "schema_version": 1,
        "target": {**target.payload(), "subject": subject},
        "status": "complete",
        "generation": str(fence.generation),
        "settled_usd": str(state.settled_usd),
        "reserved_usd": str(state.reserved_usd),
        "active_attempts": state.active_attempts,
    }


async def historical_recovery_fence(
    sessions: SessionFactory, target: InventoryTarget, *, subject: str, context: BudgetContext | None = None
) -> FunderFence:
    """Resolve an existing authority through the same trusted operator boundary."""
    target.verify_binding()
    require_sha256_digest(subject, field_name="subject")
    selected, row = await _verified_context(sessions, target, subject, context)
    if row["status"] is None or not row["track_legacy"] or row["status"] == "retired":
        raise RepairRefused("historical_authority_unavailable")
    if row["include_unscoped"] != (selected.funder_subject.subject_type == "tenant"):
        raise RepairRefused("historical_scope_mismatch")
    fence = fence_from_row(row)
    if fence.shard != target.shard:
        raise RepairRefused("target_binding_mismatch")
    return fence
