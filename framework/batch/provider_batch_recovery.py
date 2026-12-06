"""Tenant-admin recovery for provider batches accepted before local handoff persisted."""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from framework.batch.models import CompletionRequest
from framework.batch.provider_batches import (
    ANTHROPIC_JOB_CUSTOM_ID_SCHEMA,
    ProviderBatchError,
    captured_provider_batch_credentials,
    poll_provider_batch,
)
from framework.database.connection import get_database
from framework.identity.principal import PrincipalKind
from framework.services.admin_audit_log_service import record_audit_event_in_session


class ProviderBatchRecoveryNotFoundError(LookupError):
    pass


class ProviderBatchRecoveryConflictError(RuntimeError):
    pass


class ProviderBatchRecoveryVerificationError(RuntimeError):
    pass


def _required_string(value: Any, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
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
    tenant_id: str,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """List only submissions whose provider acceptance must be resolved by evidence."""

    db = await get_database()
    where = (
        "status IN ('submission_unknown', 'failed') "
        "AND abandonment_reason = 'provider_submission_outcome_unknown' "
        "AND metadata->>'tenant_id' = :tenant_id "
        "AND jsonb_typeof(metadata->'provider_batch_submission') = 'object'"
    )
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        f"""
                    SELECT id, created_at, total_items, metadata->'provider_batch_submission' AS submission
                    FROM batch_jobs
                    WHERE {where}
                    ORDER BY created_at ASC, id ASC
                    LIMIT :limit OFFSET :offset
                    """  # noqa: S608  # QRY-5: `where` is a literal predicate string defined just above; the tenant binds as :tenant_id
                    ),
                    {"tenant_id": tenant_id, "limit": limit, "offset": offset},
                )
            )
            .mappings()
            .all()
        )
        total = await session.scalar(
            sa.text(f"SELECT count(*) FROM batch_jobs WHERE {where}"),  # noqa: S608  # QRY-5: `where` is a literal predicate string defined just above; the tenant binds as :tenant_id
            {"tenant_id": tenant_id},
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


async def attach_provider_batch_submission(
    *,
    tenant_id: str,
    job_id: str,
    provider_batch_id: str,
    evidence_reference: str,
    actor_user_id: str,
    actor_principal_kind: PrincipalKind,
) -> dict[str, str]:
    """Attach a provider-confirmed batch ID and resume ordinary polling exactly once."""

    job_id = _required_string(job_id, "job_id")
    provider_batch_id = _required_string(provider_batch_id, "provider_batch_id")
    evidence_reference = _required_string(evidence_reference, "evidence_reference")
    db = await get_database()

    async with db.async_session_factory() as session:
        candidate = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT status, abandonment_reason, metadata
                    FROM batch_jobs
                    WHERE id = :job_id AND metadata->>'tenant_id' = :tenant_id
                    """
                    ),
                    {"job_id": job_id, "tenant_id": tenant_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if candidate is None:
            raise ProviderBatchRecoveryNotFoundError(job_id)
        candidate_metadata = dict(candidate["metadata"] or {})
        existing = candidate_metadata.get("provider_batch")
        if candidate["status"] == "submitted" and isinstance(existing, dict):
            if existing.get("provider_batch_id") == provider_batch_id:
                return {"job_id": job_id, "status": "submitted"}
            raise ProviderBatchRecoveryConflictError("Provider batch is already attached with a different ID")
        if candidate["status"] not in {"submission_unknown", "failed"} or (
            candidate["abandonment_reason"] != "provider_submission_outcome_unknown"
        ):
            raise ProviderBatchRecoveryConflictError("Batch job is not awaiting ambiguous-submission recovery")
        submission = candidate_metadata.get("provider_batch_submission")
        if not isinstance(submission, dict) or submission.get("schema_version") != 2:
            raise ProviderBatchRecoveryConflictError("Batch job has no valid provider-submission checkpoint")
        config = candidate_metadata.get("config")
        if not isinstance(config, dict):
            raise ProviderBatchRecoveryConflictError("Batch job has no recoverable provider request config")
        item_rows = (
            (
                await session.execute(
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

    async with db.async_session_factory() as session:
        row = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT status, abandonment_reason, metadata
                    FROM batch_jobs
                    WHERE id = :job_id AND metadata->>'tenant_id' = :tenant_id
                    FOR UPDATE
                    """
                    ),
                    {"job_id": job_id, "tenant_id": tenant_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise ProviderBatchRecoveryNotFoundError(job_id)

        metadata = dict(row["metadata"] or {})
        existing = metadata.get("provider_batch")
        if row["status"] == "submitted" and isinstance(existing, dict):
            if existing.get("provider_batch_id") == provider_batch_id:
                return {"job_id": job_id, "status": "submitted"}
            raise ProviderBatchRecoveryConflictError("Provider batch is already attached with a different ID")
        if row["status"] not in {"submission_unknown", "failed"} or (
            row["abandonment_reason"] != "provider_submission_outcome_unknown"
        ):
            raise ProviderBatchRecoveryConflictError("Batch job is not awaiting ambiguous-submission recovery")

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
            await session.execute(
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
        await session.execute(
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
            session,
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
        await session.commit()
    return {"job_id": job_id, "status": "submitted"}
