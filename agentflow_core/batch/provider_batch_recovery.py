"""Tenant-admin recovery for provider batches accepted before local handoff persisted."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.models import CompletionRequest
from agentflow_core.batch.provider_batches import (
    ANTHROPIC_JOB_CUSTOM_ID_SCHEMA,
    ProviderBatchError,
    captured_provider_batch_credentials,
    poll_provider_batch,
)
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import get_database
from agentflow_core.database.legacy_offset import legacy_offset_sql
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.principal_ref import PrincipalKind
from agentflow_core.utils.validation import is_exact_str


class ProviderBatchRecoveryNotFoundError(LookupError):
    pass


class ProviderBatchRecoveryConflictError(RuntimeError):
    pass


class ProviderBatchRecoveryVerificationError(RuntimeError):
    pass


def _required_string(value: Any, field_name: str) -> str:
    if type(value) is not str or not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty, unpadded string")
    return value


def _provider_item_count(request_counts: Any) -> int | None:
    counts: dict[str, Any]
    if isinstance(request_counts, Mapping):
        counts = dict(request_counts)
    elif callable(model_dump := getattr(request_counts, "model_dump", None)):
        dumped = model_dump()
        if not isinstance(dumped, Mapping):
            return None
        counts = dict(dumped)
    elif callable(dict_dump := getattr(request_counts, "dict", None)):
        dumped = dict_dump()
        if not isinstance(dumped, Mapping):
            return None
        counts = dict(dumped)
    else:
        return None
    for key in (
        "total",
        "requestCount",
        "request_count",
        "totalRequestCount",
        "total_request_count",
        "num_requests",
        "num_total",
    ):
        value = counts.get(key)
        if type(value) is int and value >= 0:
            return value
    status_counts = [value for key, value in counts.items() if key.startswith("num_") and type(value) is int]
    if status_counts:
        return sum(status_counts)
    values = [value for value in counts.values() if type(value) is int]
    return sum(values) if values else None


async def verify_provider_batch_attachment(
    *,
    tenant_id: str,
    job_id: str,
    request: CompletionRequest,
    submission: dict[str, Any],
    provider_batch_id: str,
) -> dict[str, Any]:
    """Retrieve the external batch under the tenant credential and verify its durable correlation."""

    provider = _required_string(submission.get("provider"), "checkpoint provider")
    model = _required_string(submission.get("model"), "checkpoint model")
    expected_item_count = submission.get("item_count")
    if type(expected_item_count) is not int or expected_item_count <= 0:
        raise ProviderBatchRecoveryConflictError("Provider-submission checkpoint has no valid item count")
    try:
        credential_params = await captured_provider_batch_credentials(
            tenant_id=tenant_id, provider_metadata={"model": model, "submission": submission}
        )
    except ProviderBatchError as exc:
        raise ProviderBatchRecoveryConflictError(str(exc)) from exc
    try:
        recovery_metadata = {
            "provider": provider,
            "model": model,
            "provider_batch_id": provider_batch_id,
            "item_count": expected_item_count,
        }
        if provider == "anthropic":
            recovery_metadata.update(
                {
                    "provider_job_name": job_id,
                    "custom_id_schema": ANTHROPIC_JOB_CUSTOM_ID_SCHEMA,
                }
            )
        result = await poll_provider_batch(
            request=request,
            provider_metadata=recovery_metadata,
            credential_params=credential_params,
        )
    except Exception as exc:
        raise ProviderBatchRecoveryVerificationError(
            "Provider batch could not be retrieved with the tenant credential"
        ) from exc
    observed = result.provider_metadata
    observed_count = _provider_item_count(observed.get("request_counts"))
    if observed_count != expected_item_count:
        raise ProviderBatchRecoveryConflictError(
            f"Provider batch item count {observed_count!r} does not match checkpoint {expected_item_count}"
        )
    expected_correlation = f"agentflow_{job_id}" if provider in {"xai", "google"} else job_id
    observed_correlation = observed.get("provider_correlation_id")
    if observed_correlation != expected_correlation:
        raise ProviderBatchRecoveryConflictError("Provider batch correlation does not match the checkpointed job")
    return {
        "provider_status": observed.get("provider_status") or result.status,
        "provider_correlation_id": observed_correlation,
        "verified_item_count": observed_count,
    }


async def list_ambiguous_provider_batch_submissions(
    *,
    limit: int,
    after: tuple[datetime, str] | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Submissions whose provider acceptance must be resolved by evidence, oldest first, after the
    ``(created_at, id)`` keyset position of the previous page's last row; with the total of all of them.
    """

    db = await get_database()
    where = (
        "status IN ('submission_unknown', 'failed') "
        "AND abandonment_reason = 'provider_submission_outcome_unknown' "
        "AND jsonb_typeof(metadata->'provider_batch_submission') = 'object'"
    )
    page_where = where
    params: dict[str, object] = {"limit": limit, "legacy_offset": legacy_offset}
    if after is not None:
        page_where += " AND (created_at, id) > (:after_created_at, :after_id)"
        params.update({"after_created_at": after[0], "after_id": after[1]})
    async with session_scope(db, session) as read_session:
        rows = (
            (
                await read_session.execute(
                    sa.text(
                        f"""
                    SELECT id, created_at, total_items, metadata->'provider_batch_submission' AS submission
                    FROM batch_jobs
                    WHERE {page_where}
                    ORDER BY created_at ASC, id ASC
                    LIMIT :limit{legacy_offset_sql(legacy_offset)}
                    """  # noqa: S608  # QRY-5[literal-fragment]: `page_where` is the literal predicate above plus a literal keyset clause, then the fixed legacy-offset literal; values bind as params
                    ),
                    params,
                )
            )
            .mappings()
            .all()
        )
        total = await read_session.scalar(
            sa.text(f"SELECT count(*) FROM batch_jobs WHERE {where}"),  # noqa: S608  # QRY-5[literal-fragment]: `where` is a literal predicate string defined just above
        )
    return [
        {
            "job_id": str(row["id"]),
            "created_at": row["created_at"],
            "submission_started_at": row["submission"].get("started_at"),
            "provider": row["submission"].get("provider"),
            "model": row["submission"].get("model"),
            "correlation_id": row["submission"].get("correlation_id"),
            "total_items": int(row["total_items"]),
        }
        for row in rows
    ], int(total or 0)


_JOB_ROW_SQL = """
    SELECT status, abandonment_reason, metadata
    FROM batch_jobs
    WHERE id = :job_id
"""
_LOCKED_JOB_ROW_SQL = _JOB_ROW_SQL + "    FOR UPDATE\n"


async def _job_row(session: AsyncSession, *, job_id: str, lock: bool) -> RowMapping:
    row = (
        (await session.execute(sa.text(_LOCKED_JOB_ROW_SQL if lock else _JOB_ROW_SQL), {"job_id": job_id}))
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ProviderBatchRecoveryNotFoundError(job_id)
    return row


def _recoverable_metadata(row: RowMapping, provider_batch_id: str) -> dict[str, Any] | None:
    """Return the job metadata when it awaits recovery; ``None`` when this batch ID is already attached."""
    metadata = dict(row["metadata"] or {})
    existing = metadata.get("provider_batch")
    if row["status"] == "submitted" and isinstance(existing, dict):
        if existing.get("provider_batch_id") == provider_batch_id:
            return None
        raise ProviderBatchRecoveryConflictError("Provider batch is already attached with a different ID")
    if row["status"] not in {"submission_unknown", "failed"} or (
        row["abandonment_reason"] != "provider_submission_outcome_unknown"
    ):
        raise ProviderBatchRecoveryConflictError("Batch job is not awaiting ambiguous-submission recovery")
    return metadata


async def attach_provider_batch_submission(
    *,
    tenant_id: str,
    job_id: str,
    provider_batch_id: str,
    evidence_reference: str,
    actor_user_id: str,
    actor_principal_kind: PrincipalKind,
    session: AsyncSession | None = None,
) -> dict[str, str]:
    """Attach a provider-confirmed batch ID and resume ordinary polling exactly once.

    The checkpoint read and the locked attach are separate transactions around the provider verification call.
    """

    job_id = _required_string(job_id, "job_id")
    provider_batch_id = _required_string(provider_batch_id, "provider_batch_id")
    evidence_reference = _required_string(evidence_reference, "evidence_reference")
    db = await get_database()

    async with session_scope(db, session) as read_session:
        candidate_metadata = _recoverable_metadata(
            await _job_row(read_session, job_id=job_id, lock=False), provider_batch_id
        )
        if candidate_metadata is None:
            return {"job_id": job_id, "status": "submitted"}
        submission = candidate_metadata.get("provider_batch_submission")
        if not isinstance(submission, dict) or submission.get("schema_version") != 2:
            raise ProviderBatchRecoveryConflictError("Batch job has no valid provider-submission checkpoint")
        config = candidate_metadata.get("config")
        if not isinstance(config, dict):
            raise ProviderBatchRecoveryConflictError("Batch job has no recoverable provider request config")
        item_rows = (
            (
                await read_session.execute(
                    sa.text("SELECT item_data FROM batch_job_items WHERE job_id = :job_id ORDER BY item_index"),
                    {"job_id": job_id},
                )
            )
            .scalars()
            .all()
        )
    request = CompletionRequest(**config, items=list(item_rows))
    verification = await verify_provider_batch_attachment(
        tenant_id=tenant_id,
        job_id=job_id,
        request=request,
        submission=submission,
        provider_batch_id=provider_batch_id,
    )

    async with write_scope(db, session) as write_session:
        row = await _job_row(write_session, job_id=job_id, lock=True)
        metadata = _recoverable_metadata(row, provider_batch_id)
        if metadata is None:
            return {"job_id": job_id, "status": "submitted"}

        locked_submission = metadata.get("provider_batch_submission")
        if locked_submission != submission:
            raise ProviderBatchRecoveryConflictError("Provider-submission checkpoint changed during verification")
        if not isinstance(locked_submission, dict) or locked_submission.get("schema_version") != 2:
            raise ProviderBatchRecoveryConflictError("Batch job has no valid provider-submission checkpoint")
        provider = _required_string(locked_submission.get("provider"), "checkpoint provider")
        model = _required_string(locked_submission.get("model"), "checkpoint model")
        provider_metadata = {
            "provider": provider,
            "model": model,
            "provider_batch_id": provider_batch_id,
            "provider_status": verification["provider_status"],
            "item_count": locked_submission["item_count"],
            "submission": locked_submission,
            "recovery_verification": verification,
            "recovered_from_ambiguous_submission": True,
            "operator_evidence_reference": evidence_reference,
        }
        metadata.pop("provider_batch_submission", None)
        metadata["provider_batch"] = provider_metadata
        try:
            await write_session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET status = 'submitted', processed_items = 0, completed_at = NULL,
                        error = NULL, abandonment_reason = NULL, metadata = CAST(:metadata AS jsonb),
                        claim_token = NULL, claim_started_at = NULL, lease_expires_at = NULL,
                        heartbeat_at = NULL, provider_poll_token = NULL,
                        provider_poll_started_at = NULL, provider_poll_owner_id = NULL,
                        provider_poll_lease_expires_at = NULL, provider_poll_heartbeat_at = NULL
                    WHERE id = :job_id
                    """
                ),
                {"job_id": job_id, "metadata": json.dumps(metadata)},
            )
        except IntegrityError as exc:
            raise ProviderBatchRecoveryConflictError(
                "Provider batch is already attributed to another AgentFlow job"
            ) from exc
        await write_session.execute(
            sa.text(
                """
                UPDATE batch_job_items
                SET status = 'pending', result = NULL, error = NULL, processed_at = NULL
                WHERE job_id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        await record_audit_event_in_session(
            write_session,
            tenant_name=tenant_id,
            actor_user_id=actor_user_id,
            actor_principal_kind=actor_principal_kind,
            action="provider_batch_submission.attach",
            resource_type="provider_batch_submission",
            resource_id=job_id,
            before={
                "status": row["status"],
                "provider": provider,
                "model": model,
                "correlation_id": locked_submission.get("correlation_id"),
            },
            after={
                "status": "submitted",
                "provider": provider,
                "model": model,
                "provider_batch_id": provider_batch_id,
                "verification": verification,
                "evidence_reference": evidence_reference,
            },
        )
    return {"job_id": job_id, "status": "submitted"}
