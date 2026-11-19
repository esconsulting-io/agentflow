# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportCallIssue=false
# pyright: reportGeneralTypeIssues=false, reportReturnType=false
"""Durable, tenant-scoped knowledge-base creation lifecycle.

The database is the lifecycle authority. Batch delivery is at-least-once;
operation and attempt versions fence stale workers and duplicate actions.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any, Literal
import uuid

from botocore.exceptions import BotoCoreError, ClientError
import sqlalchemy as sa

from config.settings import (
    KB_CREATION_CLEANUP_MAX_RETRIES,
    KB_CREATION_MAX_ACTIVE_PER_TENANT,
    KB_CREATION_OPERATIONS_ENABLED,
    KB_CREATION_RETENTION_DAYS,
    KB_CREATION_STALE_SECONDS,
)
from framework.batch.job_store import BatchJobClaimLost, BatchJobOwnership, JobMetadata, create_job_in_session
from framework.database.connection import get_async_session, set_current_tenant
from framework.database.migration_models import (
    KBCreationAttemptModel,
    KBCreationOperationModel,
    KBCreationResourceLedgerModel,
    KBCreationSourceManifestModel,
    KBCreationTransitionModel,
    KnowledgeBaseModel,
)
from framework.execution.runtime_scope_snapshot import (
    RuntimeScopeSnapshot,
    capture_current_runtime_scope_snapshot,
)
from framework.knowledge.creation_ownership import (
    CreationConflictError,
    CreationWorkerOwnership,
    claim_generated_resources,
    claim_generated_resources_in_session,
    lock_creation_worker_in_session,
    run_with_generated_resource_heartbeat,
)
from framework.knowledge.scope_policy import (
    strict_knowledge_base_creation_enabled,
    validate_knowledge_base_owner_in_session,
)
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient
from framework.plugins.contracts import ScopeRef

logger = get_logger()
_metrics = MetricsClient.get()

ACTIVE_STATUSES = frozenset({"staging", "queued", "processing", "validating", "publishing", "cleanup_pending"})
EXECUTION_STATUSES = frozenset({"queued", "processing", "validating", "publishing"})
TERMINAL_STATUSES = frozenset({"ready", "failed_clean", "escalated", "expired"})
RETAINED_INPUT_ALREADY_PRESENT = "__agentflow_retained_input_already_present__"
RETAINED_INPUT_UPLOAD_LEASE_SECONDS = max(1, KB_CREATION_STALE_SECONDS // 3)
RETAINED_INPUT_UPLOAD_RENEW_SECONDS = max(1, min(60, RETAINED_INPUT_UPLOAD_LEASE_SECONDS // 3))
RETAINED_INPUT_VERIFICATION_TIMEOUT_SECONDS = 5.0
ATTEMPT_PROGRESS = {"staging": 0, "queued": 5, "processing": 25, "validating": 75, "publishing": 90, "ready": 100}
ALLOWED_FORWARD = {
    "staging": {"queued", "cleanup_pending"},
    "queued": {"processing", "cleanup_pending"},
    "processing": {"validating", "cleanup_pending"},
    "validating": {"publishing", "cleanup_pending"},
    "publishing": {"ready", "cleanup_pending"},
    "cleanup_pending": {"failed_clean", "escalated"},
    "failed_clean": {"expired"},
    "ready": set(),
    "escalated": {"cleanup_pending"},
    "expired": set(),
}
SAFE_ERROR_MESSAGES = {
    "empty_source": "No indexable content was found. Check the source and retry.",
    "source_unavailable": "The source could not be read. Check access and retry.",
    "validation_failed": "The knowledge base did not pass readiness validation.",
    "processing_failed": "Creation could not finish. Retry after cleanup completes.",
    "budget_unavailable": ("Budget accounting needs recovery. Ask an administrator to restore it before retrying."),
    "budget_exceeded": (
        "The available budget is insufficient. Increase the budget or wait for capacity before retrying."
    ),
    "cleanup_delayed": "Cleanup is taking longer than expected. No incomplete knowledge base is available.",
    "retention_expired": "Retained inputs expired. Submit the source again.",
    "cancelled": "Creation was cancelled and its partial resources were removed.",
}


class CreationNotFoundError(LookupError):
    """The operation is not visible in the active tenant."""


class CreationLimitError(RuntimeError):
    """The tenant has reached its active operation budget."""


@dataclass(frozen=True)
class ManifestInput:
    source_type: str
    source_definition: dict[str, Any]
    object_key: str | None = None
    checksum_sha256: str | None = None
    media_type: str | None = None
    size_bytes: int | None = None


def creation_operations_enabled() -> bool:
    return KB_CREATION_OPERATIONS_ENABLED


def request_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _normalize_name(name: str) -> str:
    return " ".join(name.casefold().split())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _operation_runtime_scope_snapshot(operation: KBCreationOperationModel) -> RuntimeScopeSnapshot | None:
    runtime_context = operation.runtime_context
    if not isinstance(runtime_context, dict) or "runtime_scope_snapshot" not in runtime_context:
        raise ValueError("Knowledge-base creation operation is missing its original runtime scope snapshot")
    return RuntimeScopeSnapshot.from_payload(runtime_context["runtime_scope_snapshot"])


def _cancellation_requested(operation: KBCreationOperationModel, attempt: KBCreationAttemptModel) -> bool:
    return operation.terminal_intent == "cancelled" or attempt.cancel_requested_at is not None


def _recover_cancelled_stale_attempt_locked(
    session: Any,
    operation: KBCreationOperationModel,
    attempt: KBCreationAttemptModel,
) -> bool:
    if not _cancellation_requested(operation, attempt):
        return False
    _advance_locked(
        session,
        operation,
        attempt,
        "cleanup_pending",
        actor_type="recovery",
        outcome_code="cancel_requested",
    )
    return True


def _job_id(operation_id: uuid.UUID, attempt_number: int) -> str:
    return f"kb_create_{operation_id}_{attempt_number}"


def _allowed_actions(operation: KBCreationOperationModel, attempt: KBCreationAttemptModel) -> list[str]:
    actions: list[str] = []
    if attempt.status in EXECUTION_STATUSES | {"staging"} and attempt.cancel_requested_at is None:
        actions.append("cancel")
    if (
        attempt.status == "failed_clean"
        and operation.terminal_intent == "failed"
        and operation.retention_expires_at is not None
        and operation.retention_expires_at > _now()
    ):
        actions.append("retry")
    if attempt.status in {"failed_clean", "escalated", "expired"} and operation.dismissed_at is None:
        actions.append("dismiss")
    return actions


def _operation_owner_scope(operation: KBCreationOperationModel) -> ScopeRef | None:
    version = getattr(operation, "owner_protocol_version", None)
    owner_values = (
        getattr(operation, "owner_provider", None),
        getattr(operation, "owner_scope_type", None),
        getattr(operation, "owner_scope_id", None),
    )
    if version is None and all(value is None for value in owner_values):
        return None
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("Creation operation owner protocol is invalid")
    if any(not isinstance(value, str) or not value or value != value.strip() for value in owner_values):
        raise ValueError("Creation operation owner scope is incomplete")
    return ScopeRef(provider=owner_values[0], scope_type=owner_values[1], scope_id=owner_values[2])


def serialize_operation(operation: KBCreationOperationModel, attempt: KBCreationAttemptModel) -> dict[str, Any]:
    owner_scope = _operation_owner_scope(operation)
    safe_error = None
    if attempt.safe_error_category:
        safe_error = {
            "category": attempt.safe_error_category,
            "message": attempt.safe_error_message or SAFE_ERROR_MESSAGES.get(attempt.safe_error_category),
            "diagnostic_ref": attempt.diagnostic_ref,
        }
    payload = {
        "id": str(operation.id),
        "name": operation.name,
        "source_type": operation.source_type,
        "status": operation.status,
        "terminal_intent": operation.terminal_intent,
        "attempt": {
            "id": str(attempt.id),
            "number": attempt.number,
            "stage": attempt.stage,
            "progress_percent": attempt.progress_percent,
        },
        "allowed_actions": _allowed_actions(operation, attempt),
        "safe_error": safe_error,
        "retention_expires_at": operation.retention_expires_at,
        "version": operation.version,
        "created_at": operation.created_at,
        "updated_at": operation.updated_at,
    }
    if owner_scope is not None:
        payload.update(
            {
                "owner_protocol_version": operation.owner_protocol_version,
                "owner_intent": "product_global" if owner_scope.scope_type == "product" else "selected_scope",
                "owner_scope": owner_scope.model_dump(mode="json"),
            }
        )
    if operation.status == "ready":
        payload["knowledge_base_id"] = str(operation.target_kb_id)
    return payload


async def _latest_attempt(session: Any, operation_id: uuid.UUID, *, lock: bool = False) -> KBCreationAttemptModel:
    query = (
        sa.select(KBCreationAttemptModel)
        .where(KBCreationAttemptModel.operation_id == operation_id)
        .order_by(KBCreationAttemptModel.number.desc())
        .limit(1)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    attempt = (await session.execute(query)).scalar_one_or_none()
    if attempt is None:
        raise RuntimeError(f"Creation operation {operation_id} has no attempt")
    return attempt


async def _load_operation(
    session: Any, operation_id: str | uuid.UUID, tenant_id: str, *, lock: bool = False
) -> KBCreationOperationModel:
    query = sa.select(KBCreationOperationModel).where(
        KBCreationOperationModel.id == operation_id,
        KBCreationOperationModel.tenant_id == tenant_id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    operation = (await session.execute(query)).scalar_one_or_none()
    if operation is None:
        raise CreationNotFoundError("Knowledge-base creation operation was not found")
    return operation


async def _action_was_replayed(session: Any, operation_id: uuid.UUID, idempotency_key: str) -> bool:
    replay = (
        await session.execute(
            sa.select(KBCreationTransitionModel.id).where(
                KBCreationTransitionModel.operation_id == operation_id,
                KBCreationTransitionModel.action_idempotency_key == idempotency_key,
            )
        )
    ).first()
    return replay is not None


def _require_expected_version(operation: KBCreationOperationModel, expected_version: int) -> None:
    if operation.version != expected_version:
        raise CreationConflictError("Operation changed; refresh and try again")


async def _enforce_tenant_active_operation_budget(session: Any, tenant_id: str) -> None:
    active_count = int(
        (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(KBCreationOperationModel)
                .where(
                    KBCreationOperationModel.tenant_id == tenant_id,
                    KBCreationOperationModel.status.in_(ACTIVE_STATUSES),
                )
            )
        ).scalar_one()
    )
    if active_count >= KB_CREATION_MAX_ACTIVE_PER_TENANT:
        raise CreationLimitError("Too many active knowledge-base creation operations")


def _record_transition(
    session: Any,
    operation: KBCreationOperationModel,
    attempt: KBCreationAttemptModel,
    *,
    from_status: str | None,
    actor_type: str,
    actor_id: str | None,
    expected_version: int | None,
    outcome_code: str | None = None,
    diagnostic_ref: str | None = None,
    action_idempotency_key: str | None = None,
) -> None:
    session.add(
        KBCreationTransitionModel(
            operation_id=operation.id,
            attempt_id=attempt.id,
            from_status=from_status,
            to_status=attempt.status,
            actor_type=actor_type,
            actor_id=actor_id,
            expected_version=expected_version,
            result_version=operation.version,
            stage=attempt.stage,
            outcome_code=outcome_code,
            diagnostic_ref=diagnostic_ref,
            action_idempotency_key=action_idempotency_key,
        )
    )


def _advance_locked(
    session: Any,
    operation: KBCreationOperationModel,
    attempt: KBCreationAttemptModel,
    to_status: str,
    *,
    actor_type: str,
    actor_id: str | None = None,
    expected_version: int | None = None,
    outcome_code: str | None = None,
    action_idempotency_key: str | None = None,
) -> None:
    if expected_version is not None and operation.version != expected_version:
        raise CreationConflictError("Operation changed; refresh and try again")
    if to_status not in ALLOWED_FORWARD.get(attempt.status, set()):
        raise CreationConflictError(f"Cannot move creation from {attempt.status} to {to_status}")
    previous = attempt.status
    attempt.status = to_status
    attempt.stage = to_status
    attempt.progress_percent = ATTEMPT_PROGRESS.get(to_status, attempt.progress_percent)
    attempt.version += 1
    operation.status = to_status
    operation.version += 1
    operation.updated_at = _now()
    if to_status in TERMINAL_STATUSES:
        attempt.completed_at = _now()
    _record_transition(
        session,
        operation,
        attempt,
        from_status=previous,
        actor_type=actor_type,
        actor_id=actor_id,
        expected_version=expected_version,
        outcome_code=outcome_code,
        action_idempotency_key=action_idempotency_key,
    )


async def begin_operation_with_status(
    *,
    tenant_id: str,
    actor_id: str,
    idempotency_key: str,
    name: str,
    source_type: str,
    settings: dict[str, Any],
    manifests: list[ManifestInput],
    runtime_context: dict[str, Any],
    operation_id: uuid.UUID | None = None,
    source_processing_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Persist staging intents before any external source write.

    Server-owned source processing defaults are pinned on first admission, but
    are not request input. A replay retains the admitted policy even if those
    defaults have changed. User-selected source configuration belongs in settings.
    """
    if not creation_operations_enabled():
        raise RuntimeError("Knowledge-base creation operations are disabled")
    if not idempotency_key or idempotency_key != idempotency_key.strip() or len(idempotency_key) > 255:
        raise ValueError("Idempotency-Key must be a non-empty value of at most 255 characters")
    if not manifests:
        raise ValueError("At least one source manifest is required")
    if source_processing_config is not None and "source_config" in settings:
        raise ValueError("Source configuration must have one owner")
    if "runtime_scope_snapshot" in runtime_context:
        raise ValueError("runtime_scope_snapshot is server-owned")
    runtime_scope_snapshot = capture_current_runtime_scope_snapshot()
    runtime_scope_snapshot_payload = runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
    # The fingerprint covers the request's content identity only. object_key is
    # storage identity — even stable object keys are not part of content — so
    # including it would make every replay of an identical request look like
    # different input and 409 instead of deduplicating.
    fingerprint = request_fingerprint(
        {
            "name": name,
            "source_type": source_type,
            "settings": settings,
            "knowledge_base_binding": runtime_context.get("knowledge_base_binding"),
            "runtime_scope_path": (
                list(runtime_scope_snapshot.runtime_scope_path) if runtime_scope_snapshot is not None else None
            ),
            "manifests": [
                {
                    "source_type": manifest.source_type,
                    "source_definition": manifest.source_definition,
                    "checksum_sha256": manifest.checksum_sha256,
                    "media_type": manifest.media_type,
                    "size_bytes": manifest.size_bytes,
                }
                for manifest in manifests
            ],
        }
    )
    operation_id = operation_id or uuid.uuid4()
    target_kb_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    async with get_async_session() as session:
        existing = (
            await session.execute(
                sa.select(KBCreationOperationModel).where(
                    KBCreationOperationModel.tenant_id == tenant_id,
                    KBCreationOperationModel.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.request_fingerprint != fingerprint:
                raise CreationConflictError("Idempotency-Key was already used for different input")
            attempt = await _latest_attempt(session, existing.id)
            return serialize_operation(existing, attempt), False

        await _enforce_tenant_active_operation_budget(session, tenant_id)

        now = _now()
        binding_target = runtime_context.get("knowledge_base_binding")
        if binding_target is not None and not isinstance(binding_target, dict):
            raise ValueError("knowledge_base_binding must be an object")
        owner_scope = None
        if binding_target is not None:
            provider = binding_target.get("provider")
            scope_type = binding_target.get("scope_type")
            scope_id = binding_target.get("scope_id")
            if not all(
                isinstance(value, str) and value and value == value.strip()
                for value in (provider, scope_type, scope_id)
            ):
                raise ValueError("knowledge_base_binding owner scope is incomplete")
            owner_scope = ScopeRef(
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
            )
        if strict_knowledge_base_creation_enabled() and owner_scope is None:
            raise CreationConflictError("Creation requires a scoped knowledge-base operation")
        await validate_knowledge_base_owner_in_session(session, owner_scope)
        operation = KBCreationOperationModel(
            id=operation_id,
            tenant_id=tenant_id,
            target_kb_id=target_kb_id,
            name=name,
            normalized_name=_normalize_name(name),
            source_type=source_type,
            created_by_user_id=actor_id,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            status="staging",
            settings=(
                settings
                if source_processing_config is None
                else {**settings, "source_config": source_processing_config}
            ),
            runtime_context={
                "version": 1,
                **runtime_context,
                "runtime_scope_snapshot": runtime_scope_snapshot_payload,
            },
            owner_protocol_version=1 if owner_scope is not None else None,
            owner_provider=owner_scope.provider if owner_scope is not None else None,
            owner_scope_type=owner_scope.scope_type if owner_scope is not None else None,
            owner_scope_id=owner_scope.scope_id if owner_scope is not None else None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        attempt = KBCreationAttemptModel(
            id=attempt_id,
            operation_id=operation_id,
            number=1,
            status="staging",
            stage="staging",
            progress_percent=0,
            version=1,
            cleanup_retry_count=0,
            budget_counters={},
            checkpoint={},
            created_at=now,
            updated_at=now,
        )
        session.add_all([operation, attempt])
        # The ledger rows below FK-reference the attempt, but no ORM
        # relationship links those mappers, so the unit of work will not
        # order the inserts; the parents must land first.
        try:
            await session.flush()
            for manifest in manifests:
                session.add(
                    KBCreationSourceManifestModel(
                        operation_id=operation_id,
                        source_type=manifest.source_type,
                        source_definition=manifest.source_definition,
                        object_key=manifest.object_key,
                        checksum_sha256=manifest.checksum_sha256,
                        media_type=manifest.media_type,
                        size_bytes=manifest.size_bytes,
                        finalized_at=None,
                    )
                )
                if manifest.object_key:
                    session.add(
                        KBCreationResourceLedgerModel(
                            operation_id=operation_id,
                            attempt_id=attempt_id,
                            resource_type="source_object",
                            resource_key=manifest.object_key,
                            ownership="input",
                            status="intended",
                        )
                    )
            await session.commit()
        except sa.exc.IntegrityError as exc:
            await session.rollback()
            winner = (
                await session.execute(
                    sa.select(KBCreationOperationModel).where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationOperationModel.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if winner is None:
                name_conflict = sa.select(KBCreationOperationModel).where(
                    KBCreationOperationModel.tenant_id == tenant_id,
                    KBCreationOperationModel.normalized_name == _normalize_name(name),
                    KBCreationOperationModel.dismissed_at.is_(None),
                    KBCreationOperationModel.status.not_in({"ready", "expired"}),
                )
                if owner_scope is None:
                    name_conflict = name_conflict.where(
                        KBCreationOperationModel.owner_protocol_version.is_(None),
                        KBCreationOperationModel.owner_provider.is_(None),
                        KBCreationOperationModel.owner_scope_type.is_(None),
                        KBCreationOperationModel.owner_scope_id.is_(None),
                    )
                else:
                    name_conflict = name_conflict.where(
                        KBCreationOperationModel.owner_protocol_version == 1,
                        KBCreationOperationModel.owner_provider == owner_scope.provider,
                        KBCreationOperationModel.owner_scope_type == owner_scope.scope_type,
                        KBCreationOperationModel.owner_scope_id == owner_scope.scope_id,
                    )
                winner = (await session.execute(name_conflict)).scalar_one_or_none()
            if winner is None:
                raise
            if winner.request_fingerprint != fingerprint:
                raise CreationConflictError("An active creation with this name uses different input") from exc
            winning_attempt = await _latest_attempt(session, winner.id)
            return serialize_operation(winner, winning_attempt), False
        return serialize_operation(operation, attempt), True


async def begin_operation(
    *,
    tenant_id: str,
    actor_id: str,
    idempotency_key: str,
    name: str,
    source_type: str,
    settings: dict[str, Any],
    manifests: list[ManifestInput],
    runtime_context: dict[str, Any],
    operation_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Persist a staging intent and preserve the historical response contract."""
    operation, _created = await begin_operation_with_status(
        tenant_id=tenant_id,
        actor_id=actor_id,
        idempotency_key=idempotency_key,
        name=name,
        source_type=source_type,
        settings=settings,
        manifests=manifests,
        runtime_context=runtime_context,
        operation_id=operation_id,
    )
    return operation


async def finalize_staging_operation(
    *,
    operation_id: str,
    tenant_id: str,
    actor_id: str,
    manifests: list[ManifestInput],
) -> dict[str, Any]:
    """Confirm staged objects and atomically queue durable execution."""
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if attempt.status != "staging":
            return serialize_operation(operation, attempt)
        persisted = (
            (
                await session.execute(
                    sa.select(KBCreationSourceManifestModel).where(
                        KBCreationSourceManifestModel.operation_id == operation.id
                    )
                )
            )
            .scalars()
            .all()
        )
        by_key = {manifest.object_key: manifest for manifest in persisted}
        for manifest in manifests:
            persisted_manifest = by_key.get(manifest.object_key)
            if persisted_manifest is None:
                raise CreationConflictError("Staged source manifest does not match the operation intent")
            persisted_manifest.checksum_sha256 = manifest.checksum_sha256
            persisted_manifest.media_type = manifest.media_type
            persisted_manifest.size_bytes = manifest.size_bytes
            persisted_manifest.finalized_at = _now()
            if manifest.object_key:
                await session.execute(
                    sa.update(KBCreationResourceLedgerModel)
                    .where(
                        KBCreationResourceLedgerModel.operation_id == operation.id,
                        KBCreationResourceLedgerModel.resource_key == manifest.object_key,
                        KBCreationResourceLedgerModel.ownership == "input",
                    )
                    .values(status="present")
                )
        if _cancellation_requested(operation, attempt):
            _advance_locked(
                session,
                operation,
                attempt,
                "cleanup_pending",
                actor_type="admin",
                actor_id=actor_id,
                outcome_code="cancel_requested",
            )
        else:
            _advance_locked(session, operation, attempt, "queued", actor_type="admin", actor_id=actor_id)
            await create_job_in_session(
                session,
                job_id=_job_id(operation.id, 1),
                user_id=actor_id,
                items=[{"operation_id": str(operation.id)}],
                metadata=JobMetadata(
                    operation="kb_create",
                    tenant_id=tenant_id,
                    idempotency_key=f"{operation.id}:1",
                    config={"operation_id": str(operation.id), "runtime_context_version": 1},
                    runtime_scope_snapshot=_operation_runtime_scope_snapshot(operation),
                ),
            )
        await session.commit()
        if attempt.status == "queued":
            _metrics.increment(
                "knowledge_base.creation.accepted",
                tags=[f"tenant:{tenant_id}", f"source:{operation.source_type}"],
            )
        return serialize_operation(operation, attempt)


async def submit_operation(
    *,
    tenant_id: str,
    actor_id: str,
    idempotency_key: str,
    name: str,
    source_type: str,
    settings: dict[str, Any],
    manifests: list[ManifestInput],
    runtime_context: dict[str, Any],
    operation_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Two-phase convenience for source definitions with no external staging gap."""
    operation = await begin_operation(
        tenant_id=tenant_id,
        actor_id=actor_id,
        idempotency_key=idempotency_key,
        name=name,
        source_type=source_type,
        settings=settings,
        manifests=manifests,
        runtime_context=runtime_context,
        operation_id=operation_id,
    )
    if operation["status"] != "staging":
        return operation
    return await finalize_staging_operation(
        operation_id=operation["id"], tenant_id=tenant_id, actor_id=actor_id, manifests=manifests
    )


async def get_operation(operation_id: str, tenant_id: str) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id)
        attempt = await _latest_attempt(session, operation.id)
        return serialize_operation(operation, attempt)


async def get_operation_owner_id(operation_id: str, tenant_id: str) -> str:
    """Resolve the immutable creator of an operation for endpoint ownership checks."""
    async with get_async_session() as session:
        owner_id = (
            await session.execute(
                sa.select(KBCreationOperationModel.created_by_user_id).where(
                    KBCreationOperationModel.id == operation_id,
                    KBCreationOperationModel.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
    if owner_id is None:
        raise CreationNotFoundError("Knowledge-base creation operation was not found")
    return owner_id


async def get_operation_binding_targets(operation_ids: list[str], tenant_id: str) -> dict[str, dict[str, str] | None]:
    """Load private scope ownership metadata without exposing it in API envelopes."""
    if not operation_ids:
        return {}
    async with get_async_session() as session:
        rows = (
            await session.execute(
                sa.select(
                    KBCreationOperationModel.id,
                    KBCreationOperationModel.owner_provider,
                    KBCreationOperationModel.owner_scope_type,
                    KBCreationOperationModel.owner_scope_id,
                ).where(
                    KBCreationOperationModel.id.in_(operation_ids),
                    KBCreationOperationModel.tenant_id == tenant_id,
                )
            )
        ).all()
    targets: dict[str, dict[str, str] | None] = {}
    for operation_id, provider, scope_type, scope_id in rows:
        target = (
            {"provider": provider, "scope_type": scope_type, "scope_id": scope_id}
            if all(isinstance(value, str) and value for value in (provider, scope_type, scope_id))
            else None
        )
        targets[str(operation_id)] = target
    return targets


async def list_operations(
    tenant_id: str,
    *,
    cursor: datetime | None = None,
    limit: int = 50,
    created_by_user_id: str | None = None,
    owner_scope: tuple[str, str, str] | None = None,
    enforce_owner_scope: bool = False,
) -> tuple[list[dict[str, Any]], datetime | None]:
    async with get_async_session() as session:
        query = sa.select(KBCreationOperationModel).where(
            KBCreationOperationModel.tenant_id == tenant_id,
            KBCreationOperationModel.dismissed_at.is_(None),
        )
        if created_by_user_id is not None:
            query = query.where(KBCreationOperationModel.created_by_user_id == created_by_user_id)
        if enforce_owner_scope:
            if owner_scope is None:
                query = query.where(
                    KBCreationOperationModel.owner_provider.is_(None),
                    KBCreationOperationModel.owner_scope_type.is_(None),
                    KBCreationOperationModel.owner_scope_id.is_(None),
                )
            else:
                provider, scope_type, scope_id = owner_scope
                query = query.where(
                    KBCreationOperationModel.owner_provider == provider,
                    KBCreationOperationModel.owner_scope_type == scope_type,
                    KBCreationOperationModel.owner_scope_id == scope_id,
                )
        if cursor is not None:
            query = query.where(KBCreationOperationModel.updated_at < cursor)
        operations = (
            (await session.execute(query.order_by(KBCreationOperationModel.updated_at.desc()).limit(limit + 1)))
            .scalars()
            .all()
        )
        has_more = len(operations) > limit
        operations = operations[:limit]
        attempts = (
            (
                await session.execute(
                    sa.select(KBCreationAttemptModel)
                    .where(KBCreationAttemptModel.operation_id.in_([operation.id for operation in operations]))
                    .order_by(KBCreationAttemptModel.operation_id, KBCreationAttemptModel.number.desc())
                )
            )
            .scalars()
            .all()
        )
        latest_attempts: dict[uuid.UUID, KBCreationAttemptModel] = {}
        for attempt in attempts:
            latest_attempts.setdefault(attempt.operation_id, attempt)
        items = [serialize_operation(operation, latest_attempts[operation.id]) for operation in operations]
        next_cursor = operations[-1].updated_at if has_more and operations else None
        return items, next_cursor


async def cancel_operation(
    operation_id: str, tenant_id: str, actor_id: str, expected_version: int, idempotency_key: str
) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if await _action_was_replayed(session, operation.id, idempotency_key):
            return serialize_operation(operation, attempt)
        _require_expected_version(operation, expected_version)
        if attempt.status not in EXECUTION_STATUSES | {"staging"}:
            raise CreationConflictError("Cancellation is not allowed in the current state")
        attempt.cancel_requested_at = _now()
        operation.terminal_intent = "cancelled"
        if attempt.status == "queued":
            _advance_locked(
                session,
                operation,
                attempt,
                "cleanup_pending",
                actor_type="admin",
                actor_id=actor_id,
                expected_version=expected_version,
                outcome_code="cancel_requested",
                action_idempotency_key=idempotency_key,
            )
        else:
            operation.version += 1
            operation.updated_at = _now()
            attempt.version += 1
            attempt.updated_at = _now()
            _record_transition(
                session,
                operation,
                attempt,
                from_status=attempt.status,
                actor_type="admin",
                actor_id=actor_id,
                expected_version=expected_version,
                outcome_code="cancel_requested",
                action_idempotency_key=idempotency_key,
            )
        await session.commit()
        return serialize_operation(operation, attempt)


async def retry_operation(
    operation_id: str, tenant_id: str, actor_id: str, expected_version: int, idempotency_key: str
) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=False)
        prior = await _latest_attempt(session, operation.id, lock=False)
        if await _action_was_replayed(session, operation.id, idempotency_key):
            return serialize_operation(operation, prior)
        _require_expected_version(operation, expected_version)
        if strict_knowledge_base_creation_enabled() and _operation_owner_scope(operation) is None:
            raise CreationConflictError("Retry requires a scoped knowledge-base creation operation")
        if prior.status != "failed_clean" or operation.terminal_intent != "failed":
            raise CreationConflictError("Retry is not allowed until cleanup is verified")
        if operation.retention_expires_at is None or operation.retention_expires_at <= _now():
            raise CreationConflictError(SAFE_ERROR_MESSAGES["retention_expired"])
        manifests = (
            (
                await session.execute(
                    sa.select(KBCreationSourceManifestModel).where(
                        KBCreationSourceManifestModel.operation_id == operation.id,
                        KBCreationSourceManifestModel.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not manifests:
            raise CreationConflictError(SAFE_ERROR_MESSAGES["retention_expired"])
        retained_keys = [manifest.object_key for manifest in manifests if manifest.object_key]
        if operation.source_type != "website":
            from framework.services.s3_service import (
                TenantStorageNotProvisioned,
                TenantStorageUnavailable,
                get_s3_service,
                is_s3_bucket_missing_error,
                is_s3_error_retryable,
                is_s3_transport_error,
            )

            storage = get_s3_service(tenant_id)
            retained_prefix = f"temp/kb_creation_operations/{operation.id}/"
            # End the read transaction before remote I/O. The operation is
            # locked and fully revalidated below before any retry mutation.
            await session.commit()
            try:
                async with asyncio.timeout(RETAINED_INPUT_VERIFICATION_TIMEOUT_SECONDS):
                    retained_objects = await storage.list_files(
                        retained_prefix,
                        max_keys=len(retained_keys) + 1,
                    )
            except ClientError as error:
                if is_s3_bucket_missing_error(error):
                    raise TenantStorageNotProvisioned(tenant_id, storage.bucket_name) from error
                raise TenantStorageUnavailable(
                    tenant_id,
                    storage.bucket_name,
                    "retained inputs could not be verified.",
                    retryable=is_s3_error_retryable(error),
                ) from error
            except TimeoutError as error:
                raise TenantStorageUnavailable(
                    tenant_id,
                    storage.bucket_name,
                    "retained input verification timed out.",
                    retryable=True,
                ) from error
            except BotoCoreError as error:
                raise TenantStorageUnavailable(
                    tenant_id,
                    storage.bucket_name,
                    "retained inputs could not be verified.",
                    retryable=is_s3_transport_error(error),
                ) from error
            retained_object_keys = {item["key"] for item in retained_objects}
            if not retained_keys or not set(retained_keys).issubset(retained_object_keys):
                raise CreationConflictError(SAFE_ERROR_MESSAGES["retention_expired"])

        # Remote input verification is complete. Take the scope guard before
        # operation/worker row locks and retain it through the queue commit.
        owner_scope = _operation_owner_scope(operation)
        await validate_knowledge_base_owner_in_session(session, owner_scope)
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        prior = await _latest_attempt(session, operation.id, lock=True)
        if await _action_was_replayed(session, operation.id, idempotency_key):
            return serialize_operation(operation, prior)
        _require_expected_version(operation, expected_version)
        if prior.status != "failed_clean" or operation.terminal_intent != "failed":
            raise CreationConflictError("Retry is not allowed until cleanup is verified")
        if operation.retention_expires_at is None or operation.retention_expires_at <= _now():
            raise CreationConflictError(SAFE_ERROR_MESSAGES["retention_expired"])
        await _enforce_tenant_active_operation_budget(session, tenant_id)
        current_manifests = (
            (
                await session.execute(
                    sa.select(KBCreationSourceManifestModel).where(
                        KBCreationSourceManifestModel.operation_id == operation.id,
                        KBCreationSourceManifestModel.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        current_retained_keys = [manifest.object_key for manifest in current_manifests if manifest.object_key]
        if not current_manifests or set(current_retained_keys) != set(retained_keys):
            raise CreationConflictError(SAFE_ERROR_MESSAGES["retention_expired"])
        attempt = KBCreationAttemptModel(
            id=uuid.uuid4(),
            operation_id=operation.id,
            number=prior.number + 1,
            status="queued",
            stage="queued",
            progress_percent=5,
            version=1,
            cleanup_retry_count=0,
            budget_counters={},
            checkpoint={},
            created_at=_now(),
            updated_at=_now(),
        )
        session.add(attempt)
        # The transition row below FK-references the attempt, but no ORM
        # relationship links those mappers, so the unit of work will not
        # order the inserts; the attempt must land first.
        await session.flush()
        operation.status = "queued"
        operation.terminal_intent = None
        operation.version += 1
        operation.updated_at = _now()
        _record_transition(
            session,
            operation,
            attempt,
            from_status=None,
            actor_type="admin",
            actor_id=actor_id,
            expected_version=expected_version,
            outcome_code="retry_started",
            action_idempotency_key=idempotency_key,
        )
        await create_job_in_session(
            session,
            job_id=_job_id(operation.id, attempt.number),
            user_id=actor_id,
            items=[{"operation_id": str(operation.id)}],
            metadata=JobMetadata(
                operation="kb_create",
                tenant_id=tenant_id,
                idempotency_key=f"{operation.id}:{attempt.number}",
                config={"operation_id": str(operation.id), "runtime_context_version": 1},
                runtime_scope_snapshot=_operation_runtime_scope_snapshot(operation),
            ),
        )
        await session.commit()
        return serialize_operation(operation, attempt)


async def dismiss_operation(
    operation_id: str, tenant_id: str, actor_id: str, expected_version: int, idempotency_key: str
) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if await _action_was_replayed(session, operation.id, idempotency_key):
            return serialize_operation(operation, attempt)
        _require_expected_version(operation, expected_version)
        if attempt.status not in {"failed_clean", "escalated", "expired"}:
            raise CreationConflictError("Dismiss is not allowed in the current state")
        operation.dismissed_at = _now()
        operation.version += 1
        operation.updated_at = _now()
        _record_transition(
            session,
            operation,
            attempt,
            from_status=attempt.status,
            actor_type="admin",
            actor_id=actor_id,
            expected_version=expected_version,
            outcome_code="dismissed",
            action_idempotency_key=idempotency_key,
        )
        await session.commit()
        return serialize_operation(operation, attempt)


async def lease_operation(operation_id: str, tenant_id: str, lease_token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        if operation.runtime_context.get("version") != 1:
            raise ValueError("Unsupported creation runtime context version")
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if attempt.status != "queued":
            raise CreationConflictError("Creation attempt is not queued")
        if _cancellation_requested(operation, attempt):
            raise CreationConflictError("Creation was cancelled")
        _advance_locked(session, operation, attempt, "processing", actor_type="worker")
        attempt.lease_token = lease_token
        attempt.lease_expires_at = _now() + timedelta(seconds=KB_CREATION_STALE_SECONDS)
        attempt.heartbeat_at = _now()
        await session.commit()
        return serialize_operation(operation, attempt), dict(operation.settings)


async def advance_worker_stage(
    operation_id: str, tenant_id: str, lease_token: str, to_status: Literal["validating", "publishing"]
) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if attempt.lease_token != lease_token or attempt.lease_expires_at is None or attempt.lease_expires_at <= _now():
            raise CreationConflictError("Creation worker lease is stale")
        if attempt.cancel_requested_at is not None or operation.terminal_intent == "cancelled":
            raise CreationConflictError("Creation was cancelled")
        _advance_locked(session, operation, attempt, to_status, actor_type="worker")
        attempt.heartbeat_at = _now()
        attempt.lease_expires_at = _now() + timedelta(seconds=KB_CREATION_STALE_SECONDS)
        await session.commit()
        return serialize_operation(operation, attempt)


async def renew_operation_lease(operation_id: str, tenant_id: str, lease_token: str) -> None:
    """Renew a live worker lease and fence work after cancellation or replacement."""
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if (
            attempt.status not in EXECUTION_STATUSES
            or attempt.lease_token != lease_token
            or attempt.lease_expires_at is None
            or attempt.lease_expires_at <= _now()
        ):
            raise CreationConflictError("Creation worker lease was replaced")
        if attempt.cancel_requested_at is not None or operation.terminal_intent == "cancelled":
            raise CreationConflictError("Creation was cancelled")
        attempt.heartbeat_at = _now()
        attempt.lease_expires_at = _now() + timedelta(seconds=KB_CREATION_STALE_SECONDS)
        attempt.updated_at = _now()
        await session.commit()


async def _run_with_lease_heartbeat(
    awaitable: Any,
    operation_id: str,
    tenant_id: str,
    lease_token: str,
    ownership: BatchJobOwnership,
) -> Any:
    async def heartbeat() -> None:
        from framework.batch.job_store import refresh_processing_lease

        batch_ownership = ownership
        interval = max(0.01, min(30.0, KB_CREATION_STALE_SECONDS / 3))
        while True:
            await asyncio.sleep(interval)
            await renew_operation_lease(operation_id, tenant_id, lease_token)
            refreshed = await refresh_processing_lease(batch_ownership)
            if refreshed is None:
                raise BatchJobClaimLost(f"Processing claim lost for batch job {ownership.job_id}")
            batch_ownership = refreshed

    work_task = asyncio.create_task(awaitable)
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        done, _ = await asyncio.wait({work_task, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat_task in done:
            await heartbeat_task
        return await work_task
    finally:
        for task in (work_task, heartbeat_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(work_task, heartbeat_task, return_exceptions=True)


async def publish_operation(
    operation_id: str,
    tenant_id: str,
    lease_token: str,
    *,
    ownership: CreationWorkerOwnership | None = None,
) -> dict[str, Any]:
    """Atomically activate the provisional KB and win the publish fence."""
    async with get_async_session() as session:
        if ownership is not None:
            operation_kb_id = await session.scalar(
                sa.select(KBCreationOperationModel.target_kb_id).where(
                    KBCreationOperationModel.id == operation_id, KBCreationOperationModel.tenant_id == tenant_id
                )
            )
            if operation_kb_id is None:
                raise CreationNotFoundError("Creation operation is unavailable")
            await lock_creation_worker_in_session(session, ownership, kb_id=operation_kb_id, stage="publishing")
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if (
            attempt.status != "publishing"
            or attempt.lease_token != lease_token
            or attempt.lease_expires_at is None
            or attempt.lease_expires_at <= _now()
        ):
            raise CreationConflictError("Creation worker cannot publish from the current state")
        if attempt.cancel_requested_at is not None or operation.terminal_intent == "cancelled":
            raise CreationConflictError("Creation was cancelled")
        chunks = int(
            (
                await session.execute(
                    sa.text("SELECT count(*) FROM kb_documents WHERE kb_id = CAST(:kb_id AS uuid)"),
                    {"kb_id": str(operation.target_kb_id)},
                )
            ).scalar_one()
        )
        if chunks <= 0:
            raise ValueError("empty_source")
        main_agent_id = await session.scalar(
            sa.text(
                "SELECT id FROM agents WHERE name = 'MainAgent' AND is_system_agent = true AND is_active = true LIMIT 1"
            )
        )
        if not main_agent_id:
            raise RuntimeError("Required MainAgent assignment is unavailable")
        await session.execute(
            sa.text(
                """
                INSERT INTO agent_knowledge_bases (agent_id, knowledge_base_id, is_active)
                VALUES (:agent_id, CAST(:kb_id AS uuid), true)
                ON CONFLICT (agent_id, knowledge_base_id)
                DO UPDATE SET is_active = true, updated_at = CURRENT_TIMESTAMP
                """
            ),
            {"agent_id": main_agent_id, "kb_id": str(operation.target_kb_id)},
        )
        binding_target = (operation.runtime_context or {}).get("knowledge_base_binding")
        if binding_target is not None:
            if not isinstance(binding_target, dict):
                raise ValueError("knowledge_base_binding must be an object")
            from framework.services.scoped_resource_binding_service import (
                upsert_scoped_resource_binding_in_session,
            )

            await upsert_scoped_resource_binding_in_session(
                session,
                provider=binding_target.get("provider"),
                scope_type=binding_target.get("scope_type"),
                scope_id=binding_target.get("scope_id"),
                resource_type="knowledge_base",
                resource_id=str(operation.target_kb_id),
                binding_action="add",
            )
        activated = await session.execute(
            sa.update(KnowledgeBaseModel)
            .where(
                KnowledgeBaseModel.id == operation.target_kb_id,
                KnowledgeBaseModel.is_active.is_(False),
                KnowledgeBaseModel.source_index_empty.is_(False),
            )
            .values(
                is_active=True,
                source_index_empty=False,
                updated_at=_now(),
                config=sa.text("jsonb_set(config, '{source_config,processing_status}', '\"ready\"'::jsonb, true)"),
            )
        )
        if activated.rowcount != 1:
            raise CreationConflictError("Provisional knowledge base is missing or already published")
        _advance_locked(session, operation, attempt, "ready", actor_type="worker", outcome_code="published")
        await session.commit()
        _metrics.increment("knowledge_base.creation.terminal", tags=[f"tenant:{tenant_id}", "outcome:ready"])
        return serialize_operation(operation, attempt)


async def fail_operation(
    operation_id: str,
    tenant_id: str,
    *,
    category: str,
    diagnostic_ref: str,
    retain_inputs: bool = True,
    expected_lease_token: str | None = None,
    expected_status: str | None = None,
) -> dict[str, Any]:
    safe_category = category if category in SAFE_ERROR_MESSAGES else "processing_failed"
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if expected_lease_token is not None and attempt.lease_token != expected_lease_token:
            raise CreationConflictError("Creation worker lease was replaced")
        if expected_status is not None and attempt.status != expected_status:
            return serialize_operation(operation, attempt)
        if attempt.status not in EXECUTION_STATUSES | {"staging"}:
            return serialize_operation(operation, attempt)
        cancelled = _cancellation_requested(operation, attempt)
        if cancelled:
            safe_category = "cancelled"
            retain_inputs = False
        else:
            operation.terminal_intent = "failed"
        if retain_inputs and operation.retention_expires_at is None:
            retry_deadline = _now() + timedelta(days=KB_CREATION_RETENTION_DAYS)
            if operation.source_type != "website":
                retry_window_deadline = operation.created_at + timedelta(days=KB_CREATION_RETENTION_DAYS)
                retry_deadline = min(retry_deadline, retry_window_deadline)
            operation.retention_expires_at = retry_deadline
        attempt.safe_error_category = safe_category
        attempt.safe_error_message = SAFE_ERROR_MESSAGES[safe_category]
        attempt.diagnostic_ref = diagnostic_ref
        _advance_locked(session, operation, attempt, "cleanup_pending", actor_type="worker", outcome_code=safe_category)
        await session.commit()
        return serialize_operation(operation, attempt)


async def complete_cleanup(
    operation_id: str,
    tenant_id: str,
    *,
    verified: bool,
    error_category: str | None = None,
) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if attempt.status != "cleanup_pending":
            return serialize_operation(operation, attempt)
        if verified:
            if operation.terminal_intent == "cancelled":
                attempt.safe_error_category = "cancelled"
                attempt.safe_error_message = SAFE_ERROR_MESSAGES["cancelled"]
            _advance_locked(
                session,
                operation,
                attempt,
                "failed_clean",
                actor_type="worker",
                outcome_code="cleanup_verified",
            )
        else:
            attempt.cleanup_retry_count += 1
            attempt.safe_error_category = "cleanup_delayed"
            attempt.safe_error_message = SAFE_ERROR_MESSAGES["cleanup_delayed"]
            if attempt.cleanup_retry_count >= KB_CREATION_CLEANUP_MAX_RETRIES:
                _advance_locked(
                    session,
                    operation,
                    attempt,
                    "escalated",
                    actor_type="worker",
                    outcome_code=error_category,
                )
            else:
                operation.version += 1
                operation.updated_at = _now()
        await session.commit()
        return serialize_operation(operation, attempt)


async def operation_execution_context(
    operation_id: str, tenant_id: str
) -> tuple[KBCreationOperationModel, list[KBCreationSourceManifestModel]]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id)
        manifests = (
            (
                await session.execute(
                    sa.select(KBCreationSourceManifestModel).where(
                        KBCreationSourceManifestModel.operation_id == operation.id,
                        KBCreationSourceManifestModel.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        session.expunge(operation)
        for manifest in manifests:
            session.expunge(manifest)
        return operation, list(manifests)


async def _operation_context(operation_id: str, tenant_id: str) -> KBCreationOperationModel:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id)
        session.expunge(operation)
        return operation


async def _delete_retained_input(manifest: KBCreationSourceManifestModel, tenant_id: str) -> None:
    if not manifest.object_key:
        return
    storage = manifest.source_definition.get("storage")
    if storage != "s3":
        raise RuntimeError(f"Unsupported retained-input storage {storage!r} for manifest {manifest.id}")
    from framework.services.s3_service import get_s3_service

    await get_s3_service(tenant_id).delete_file(manifest.object_key)


async def claim_retained_input_upload(operation_id: str, tenant_id: str, object_key: str) -> str | None:
    """Claim a short upload lease, or report content already in durable custody."""
    lease_token = uuid.uuid4().hex
    now = _now()
    async with get_async_session() as session:
        claimed = (
            await session.execute(
                sa.update(KBCreationResourceLedgerModel)
                .where(
                    KBCreationResourceLedgerModel.operation_id == operation_id,
                    KBCreationResourceLedgerModel.resource_key == object_key,
                    KBCreationResourceLedgerModel.ownership == "input",
                    sa.or_(
                        KBCreationResourceLedgerModel.status == "intended",
                        sa.and_(
                            KBCreationResourceLedgerModel.status == "uploading",
                            KBCreationResourceLedgerModel.upload_lease_expires_at < now,
                        ),
                    ),
                    sa.exists(
                        sa.select(KBCreationSourceManifestModel.id)
                        .join(KBCreationOperationModel)
                        .where(
                            KBCreationSourceManifestModel.operation_id == KBCreationResourceLedgerModel.operation_id,
                            KBCreationSourceManifestModel.object_key == object_key,
                            KBCreationSourceManifestModel.deleted_at.is_(None),
                            KBCreationOperationModel.tenant_id == tenant_id,
                        )
                    ),
                )
                .values(
                    status="uploading",
                    upload_lease_token=lease_token,
                    upload_lease_expires_at=now + timedelta(seconds=RETAINED_INPUT_UPLOAD_LEASE_SECONDS),
                )
                .returning(KBCreationResourceLedgerModel.id)
            )
        ).scalar_one_or_none()
        if claimed is None:
            ledger = (
                await session.execute(
                    sa.select(KBCreationResourceLedgerModel)
                    .join(KBCreationOperationModel)
                    .where(
                        KBCreationResourceLedgerModel.operation_id == operation_id,
                        KBCreationResourceLedgerModel.resource_key == object_key,
                        KBCreationResourceLedgerModel.ownership == "input",
                        KBCreationOperationModel.tenant_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            already_present = ledger is not None and ledger.status == "present" and ledger.upload_lease_token is None
        else:
            already_present = False
            await session.execute(
                sa.update(KBCreationAttemptModel)
                .where(
                    KBCreationAttemptModel.operation_id == operation_id,
                    KBCreationAttemptModel.status == "staging",
                )
                .values(updated_at=now, heartbeat_at=now)
            )
        await session.commit()
    if claimed is not None:
        return lease_token
    if already_present:
        return RETAINED_INPUT_ALREADY_PRESENT
    return None


async def renew_retained_input_upload(
    operation_id: str,
    tenant_id: str,
    object_key: str,
    lease_token: str,
) -> bool:
    """Renew one live upload lease and its staging-attempt heartbeat."""
    now = _now()
    async with get_async_session() as session:
        renewed = (
            await session.execute(
                sa.update(KBCreationResourceLedgerModel)
                .where(
                    KBCreationResourceLedgerModel.operation_id == operation_id,
                    KBCreationResourceLedgerModel.resource_key == object_key,
                    KBCreationResourceLedgerModel.ownership == "input",
                    KBCreationResourceLedgerModel.status.in_({"uploading", "cleanup_pending"}),
                    KBCreationResourceLedgerModel.upload_lease_token == lease_token,
                    KBCreationResourceLedgerModel.upload_lease_expires_at > now,
                    sa.exists(
                        sa.select(KBCreationOperationModel.id).where(
                            KBCreationOperationModel.id == KBCreationResourceLedgerModel.operation_id,
                            KBCreationOperationModel.tenant_id == tenant_id,
                        )
                    ),
                )
                .values(upload_lease_expires_at=now + timedelta(seconds=RETAINED_INPUT_UPLOAD_LEASE_SECONDS))
                .returning(KBCreationResourceLedgerModel.id)
            )
        ).scalar_one_or_none()
        if renewed is not None:
            await session.execute(
                sa.update(KBCreationAttemptModel)
                .where(
                    KBCreationAttemptModel.operation_id == operation_id,
                    KBCreationAttemptModel.status == "staging",
                )
                .values(updated_at=now, heartbeat_at=now)
            )
        await session.commit()
    return renewed is not None


async def finish_retained_input_upload(
    operation_id: str,
    tenant_id: str,
    object_key: str,
    lease_token: str,
    *,
    succeeded: bool,
    executor_settled: bool = False,
) -> bool | None:
    """Finish a claim and report whether durable custody accepted the object.

    ``True`` means the object is accepted and must not be deleted. ``False``
    means cleanup owns deletion. ``None`` means the caller must not settle or
    delete yet: either another writer superseded this lease, or this lease's
    failed executor has not definitively stopped writing and must retry with
    ``executor_settled=True`` once it has.

    A failed upload keeps its lease only while its blocking executor may still
    write. Once the executor definitively settles, cleanup can proceed.
    """
    async with get_async_session() as session:
        ledger = (
            await session.execute(
                sa.select(KBCreationResourceLedgerModel)
                .join(KBCreationOperationModel)
                .where(
                    KBCreationResourceLedgerModel.operation_id == operation_id,
                    KBCreationResourceLedgerModel.resource_key == object_key,
                    KBCreationResourceLedgerModel.ownership == "input",
                    KBCreationOperationModel.tenant_id == tenant_id,
                )
                .with_for_update(of=KBCreationResourceLedgerModel)
            )
        ).scalar_one_or_none()
        if ledger is None:
            return False
        if ledger.upload_lease_token != lease_token:
            if ledger.status in {"intended", "uploading", "present"}:
                # A replacement writer or accepted same-key object owns custody.
                return None
            return False

        preserve_failed_upload_lease = ledger.status == "uploading" and not succeeded and not executor_settled
        if ledger.status == "uploading":
            if succeeded:
                ledger.status = "present"
                accepted: bool | None = True
            elif executor_settled:
                ledger.status = "intended"
                accepted = False
            else:
                accepted = None
        elif ledger.status == "present":
            # Durable custody already accepted this content-stable object.
            accepted = True
        else:
            accepted = False
        if not preserve_failed_upload_lease:
            ledger.upload_lease_token = None
            ledger.upload_lease_expires_at = None
        await session.execute(
            sa.update(KBCreationAttemptModel)
            .where(
                KBCreationAttemptModel.operation_id == operation_id,
                KBCreationAttemptModel.status == "staging",
            )
            .values(updated_at=_now(), heartbeat_at=_now())
        )
        await session.commit()
        return accepted


async def release_retained_inputs(operation_id: str, tenant_id: str) -> None:
    """Delete operation-owned source custody after ready/expiry."""
    operation, manifests = await operation_execution_context(operation_id, tenant_id)
    object_keys = [manifest.object_key for manifest in manifests if manifest.object_key]
    deferred_keys: set[str] = set()
    now = _now()
    async with get_async_session() as session:
        ledgers = (
            (
                await session.execute(
                    sa.select(KBCreationResourceLedgerModel)
                    .join(KBCreationOperationModel)
                    .where(
                        KBCreationResourceLedgerModel.operation_id == operation.id,
                        KBCreationResourceLedgerModel.ownership == "input",
                        KBCreationResourceLedgerModel.resource_key.in_(object_keys),
                        KBCreationOperationModel.tenant_id == tenant_id,
                    )
                    .with_for_update(of=KBCreationResourceLedgerModel)
                )
            )
            .scalars()
            .all()
            if object_keys
            else []
        )
        for ledger in ledgers:
            active_upload = (
                ledger.upload_lease_token is not None
                and ledger.upload_lease_expires_at is not None
                and ledger.upload_lease_expires_at > now
            )
            if ledger.status == "uploading":
                ledger.status = "cleanup_pending"
            if ledger.status == "cleanup_pending" and active_upload:
                deferred_keys.add(ledger.resource_key)
                continue
            ledger.status = "cleanup_pending"
            ledger.upload_lease_token = None
            ledger.upload_lease_expires_at = None
            ledger.last_error_category = None
        await session.commit()

    deleted_manifest_ids: list[uuid.UUID] = []
    deleted_keys: list[str] = []
    failed_keys: list[str] = []
    for manifest in manifests:
        if manifest.object_key in deferred_keys:
            continue
        try:
            await _delete_retained_input(manifest, tenant_id)
        except Exception:  # noqa: BLE001 - ledger records the retryable custody failure.
            if manifest.object_key:
                failed_keys.append(manifest.object_key)
            continue
        deleted_manifest_ids.append(manifest.id)
        if manifest.object_key:
            deleted_keys.append(manifest.object_key)

    if deleted_manifest_ids or failed_keys:
        settled_at = _now()
        async with get_async_session() as session:
            if deleted_manifest_ids:
                await session.execute(
                    sa.update(KBCreationSourceManifestModel)
                    .where(KBCreationSourceManifestModel.id.in_(deleted_manifest_ids))
                    .values(deleted_at=settled_at)
                )
                await session.execute(
                    sa.update(KBCreationResourceLedgerModel)
                    .where(
                        KBCreationResourceLedgerModel.operation_id == operation.id,
                        KBCreationResourceLedgerModel.ownership == "input",
                        KBCreationResourceLedgerModel.resource_key.in_(deleted_keys),
                    )
                    .values(status="absent", verified_at=settled_at, last_error_category=None)
                )
            if failed_keys:
                await session.execute(
                    sa.update(KBCreationResourceLedgerModel)
                    .where(
                        KBCreationResourceLedgerModel.operation_id == operation.id,
                        KBCreationResourceLedgerModel.ownership == "input",
                        KBCreationResourceLedgerModel.resource_key.in_(failed_keys),
                    )
                    .values(status="cleanup_pending", last_error_category="input_cleanup_delayed")
                )
            await session.commit()

    if deferred_keys or failed_keys:
        raise RuntimeError("One or more retained inputs could not be removed")


async def compensate_operation(
    operation_id: str,
    tenant_id: str,
    *,
    expected_lease_token: str | None = None,
) -> dict[str, Any]:
    """Replay provisional cleanup and delete input custody when retention is disabled."""
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if expected_lease_token is not None and attempt.lease_token != expected_lease_token:
            raise CreationConflictError("Creation worker lease was replaced")
        if attempt.status != "cleanup_pending":
            return serialize_operation(operation, attempt)
        resource_lease = await claim_generated_resources_in_session(
            session, operation_id=operation.id, attempt_id=attempt.id, kb_id=operation.target_kb_id, cleanup=True
        )
        if resource_lease is None:
            # Active work still owns this prefix, including a cancelled SDK
            # transfer draining after its operation heartbeat has stopped.
            return serialize_operation(operation, attempt)
        cancelled = _cancellation_requested(operation, attempt)
        cleanup_inputs = cancelled or (operation.terminal_intent == "failed" and operation.retention_expires_at is None)
        session.expunge(operation)
        await session.commit()
    from framework.knowledge.kb_lifecycle import delete_kb_resources_by_identity

    # Cleanup must never depend on settings constructibility: delete by the
    # operation row's identities instead of rebuilding a KnowledgeBase from
    # stored settings, whose shape can outgrow the constructor.
    async def cleanup_resources() -> dict[str, Any]:
        result = await delete_kb_resources_by_identity(
            kb_id=str(operation.target_kb_id),
            kb_name=operation.name,
            include_legacy_uploads=False,
        )
        async with get_async_session() as session:
            await session.execute(
                sa.update(KBCreationResourceLedgerModel)
                .where(
                    KBCreationResourceLedgerModel.operation_id == operation.id,
                    KBCreationResourceLedgerModel.ownership == "generated",
                )
                .values(
                    status="absent" if result.verified else "cleanup_pending",
                    cleanup_attempts=KBCreationResourceLedgerModel.cleanup_attempts + 1,
                    last_error_category=None if result.verified else "cleanup_delayed",
                    verified_at=_now() if result.verified else None,
                )
            )
            await session.commit()
        inputs_verified = True
        if cleanup_inputs:
            try:
                await release_retained_inputs(operation_id, tenant_id)
            except RuntimeError:
                inputs_verified = False
        return await complete_cleanup(
            operation_id,
            tenant_id,
            verified=result.verified and inputs_verified,
            error_category=None if result.verified and inputs_verified else "cleanup_delayed",
        )

    return await run_with_generated_resource_heartbeat(cleanup_resources(), resource_lease)


async def _recover_stranded_staging_operation(
    operation_id: str,
    tenant_id: str,
    *,
    stale_before: datetime,
) -> dict[str, Any]:
    async with get_async_session() as session:
        operation = await _load_operation(session, operation_id, tenant_id, lock=True)
        attempt = await _latest_attempt(session, operation.id, lock=True)
        if attempt.status != "staging" or attempt.updated_at >= stale_before:
            return serialize_operation(operation, attempt)

        operation.terminal_intent = "failed"
        attempt.safe_error_category = "source_unavailable"
        attempt.safe_error_message = SAFE_ERROR_MESSAGES["source_unavailable"]
        attempt.diagnostic_ref = uuid.uuid4().hex
        _advance_locked(
            session,
            operation,
            attempt,
            "cleanup_pending",
            actor_type="recovery",
            outcome_code="source_unavailable",
        )
        await session.commit()

    return await compensate_operation(operation_id, tenant_id)


async def recover_creation_operations(tenant_id: str) -> dict[str, int]:
    """Requeue stale work, retry cleanup, and expire retained inputs."""
    now = _now()
    recovered = cleaned = expired = escalated = 0
    cleanup_operation_ids: list[str] = []
    finalization_operation_ids: list[str] = []
    input_cleanup_operation_ids: list[str] = []
    stranded_staging_operation_ids: list[str] = []
    stale_before = now - timedelta(seconds=KB_CREATION_STALE_SECONDS)
    async with get_async_session() as session:
        stale_attempts = (
            (
                await session.execute(
                    sa.select(KBCreationOperationModel)
                    .join(KBCreationAttemptModel)
                    .where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationOperationModel.status.in_({"queued", "processing", "validating", "publishing"}),
                        ~sa.exists(
                            sa.select(KBCreationResourceLedgerModel.id).where(
                                KBCreationResourceLedgerModel.operation_id == KBCreationOperationModel.id,
                                KBCreationResourceLedgerModel.ownership == "generated",
                                KBCreationResourceLedgerModel.upload_lease_token.is_not(None),
                                KBCreationResourceLedgerModel.upload_lease_expires_at > now,
                            )
                        ),
                        sa.or_(
                            sa.and_(
                                KBCreationAttemptModel.status.in_({"processing", "validating", "publishing"}),
                                KBCreationAttemptModel.lease_expires_at < now,
                            ),
                            sa.and_(
                                KBCreationAttemptModel.status == "queued",
                                KBCreationAttemptModel.updated_at < stale_before,
                            ),
                        ),
                    )
                    .with_for_update(of=KBCreationOperationModel, skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        stranded_staging_operation_ids = [
            str(value)
            for value in (
                await session.execute(
                    sa.select(KBCreationOperationModel.id)
                    .join(KBCreationAttemptModel)
                    .where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationAttemptModel.status == "staging",
                        KBCreationAttemptModel.updated_at < stale_before,
                    )
                    .distinct()
                )
            ).scalars()
        ]
        for operation in stale_attempts:
            attempt = await _latest_attempt(session, operation.id, lock=True)
            if not (
                attempt.status in {"processing", "validating", "publishing"}
                and attempt.lease_expires_at is not None
                and attempt.lease_expires_at < now
                or attempt.status == "queued"
                and attempt.updated_at < stale_before
            ):
                continue
            if _recover_cancelled_stale_attempt_locked(session, operation, attempt):
                continue
            try:
                runtime_scope_snapshot = _operation_runtime_scope_snapshot(operation)
            except ValueError:
                _advance_locked(
                    session,
                    operation,
                    attempt,
                    "cleanup_pending",
                    actor_type="recovery",
                    outcome_code="legacy_runtime_scope_unavailable",
                )
                recovered += 1
                continue
            previous = attempt.status
            attempt.status = "queued"
            attempt.stage = "queued"
            attempt.lease_token = None
            attempt.lease_expires_at = None
            attempt.version += 1
            operation.status = "queued"
            operation.version += 1
            _record_transition(
                session,
                operation,
                attempt,
                from_status=previous,
                actor_type="recovery",
                actor_id=None,
                expected_version=None,
                outcome_code="stale_queue_requeued" if previous == "queued" else "stale_lease_requeued",
            )
            await create_job_in_session(
                session,
                job_id=f"{_job_id(operation.id, attempt.number)}_recovery_{attempt.version}",
                user_id=operation.created_by_user_id,
                items=[{"operation_id": str(operation.id)}],
                metadata=JobMetadata(
                    operation="kb_create",
                    tenant_id=tenant_id,
                    config={"operation_id": str(operation.id), "runtime_context_version": 1},
                    runtime_scope_snapshot=runtime_scope_snapshot,
                ),
            )
            recovered += 1

        expiring_operation_ids = [
            str(value)
            for value in (
                await session.execute(
                    sa.select(KBCreationOperationModel.id).where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationOperationModel.retention_expires_at <= now,
                        KBCreationOperationModel.status.in_({"failed_clean", "escalated", "cleanup_pending"}),
                    )
                )
            ).scalars()
        ]
        cleanup_operation_ids = [
            str(value)
            for value in (
                await session.execute(
                    sa.select(KBCreationOperationModel.id)
                    .where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationOperationModel.status == "cleanup_pending",
                    )
                    .distinct()
                )
            ).scalars()
        ]
        finalization_operation_ids = [
            str(value)
            for value in (
                await session.execute(
                    sa.select(KBCreationOperationModel.id)
                    .join(KBCreationResourceLedgerModel)
                    .where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationOperationModel.status == "ready",
                        KBCreationResourceLedgerModel.resource_type == "runtime_registration",
                        KBCreationResourceLedgerModel.status.in_({"intended", "failed"}),
                    )
                    .distinct()
                )
            ).scalars()
        ]
        input_cleanup_operation_ids = [
            str(value)
            for value in (
                await session.execute(
                    sa.select(KBCreationOperationModel.id)
                    .join(KBCreationResourceLedgerModel)
                    .where(
                        KBCreationOperationModel.tenant_id == tenant_id,
                        KBCreationOperationModel.status == "ready",
                        KBCreationResourceLedgerModel.ownership == "input",
                        KBCreationResourceLedgerModel.status == "cleanup_pending",
                    )
                    .distinct()
                )
            ).scalars()
        ]
        await session.commit()
    for expiring_operation_id in expiring_operation_ids:
        try:
            await release_retained_inputs(expiring_operation_id, tenant_id)
        except RuntimeError:
            logger.warning(
                "Retained-input expiry remains pending after recovery scan",
                event="knowledge_base_creation_retention_expiry_pending",
                data={"operation_id": expiring_operation_id, "tenant": tenant_id},
            )
            continue
        async with get_async_session() as session:
            operation = await _load_operation(session, expiring_operation_id, tenant_id, lock=True)
            if operation.status == "failed_clean":
                attempt = await _latest_attempt(session, operation.id, lock=True)
                _advance_locked(
                    session,
                    operation,
                    attempt,
                    "expired",
                    actor_type="recovery",
                    outcome_code="retention_expired",
                )
                await session.commit()
                expired += 1
    for staging_operation_id in stranded_staging_operation_ids:
        result = await _recover_stranded_staging_operation(
            staging_operation_id,
            tenant_id,
            stale_before=stale_before,
        )
        if result["status"] == "failed_clean":
            cleaned += 1
    for cleanup_operation_id in cleanup_operation_ids:
        try:
            result = await compensate_operation(cleanup_operation_id, tenant_id)
        except Exception as exc:  # noqa: BLE001 - one failed cleanup must not starve tenant recovery.
            logger.error(
                "Knowledge-base cleanup recovery failed",
                event="knowledge_base_creation_cleanup_recovery_failed",
                data={
                    "operation_id": cleanup_operation_id,
                    "tenant": tenant_id,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            continue
        if result["status"] == "failed_clean":
            cleaned += 1
        elif result["status"] == "escalated":
            escalated += 1
    for finalization_operation_id in finalization_operation_ids:
        try:
            await finalize_ready_operation(finalization_operation_id, tenant_id)
        except Exception as exc:  # noqa: BLE001 - retain failed ledger state for the next scan.
            logger.error(
                "Knowledge-base runtime finalization recovery failed",
                event="knowledge_base_creation_finalization_recovery_failed",
                data={
                    "operation_id": finalization_operation_id,
                    "tenant": tenant_id,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
    for input_cleanup_operation_id in input_cleanup_operation_ids:
        try:
            await release_retained_inputs(input_cleanup_operation_id, tenant_id)
        except RuntimeError:
            logger.warning(
                "Retained-input cleanup remains pending after recovery scan",
                event="knowledge_base_creation_input_cleanup_pending",
                data={"operation_id": input_cleanup_operation_id, "tenant": tenant_id},
            )
    _metrics.gauge("knowledge_base.creation.recovered", recovered, tags=[f"tenant:{tenant_id}"])
    _metrics.gauge("knowledge_base.creation.retention_expired", expired, tags=[f"tenant:{tenant_id}"])
    return {"recovered": recovered, "cleaned": cleaned, "expired": expired, "escalated": escalated}


async def audit_legacy_kb_readiness(*, apply_quarantine: bool = False) -> dict[str, int]:
    """Classify historical rows before lifecycle enablement.

    This is intentionally never called at application startup or by the migration.
    Operators review the dry-run counts before explicitly quarantining rows that
    cannot prove indexed content and a valid source contract.
    """
    verified = quarantined = rejected = 0
    async with get_async_session() as session:
        rows = (
            await session.execute(
                sa.text(
                    """
                    SELECT k.id::text AS id,
                           k.is_active,
                           k.config,
                           count(DISTINCT d.id) AS chunk_count,
                           count(DISTINCT ak.agent_id) FILTER (WHERE ak.is_active = true) AS assignment_count
                    FROM knowledge_bases k
                    LEFT JOIN kb_documents d ON d.kb_id = k.id
                    LEFT JOIN agent_knowledge_bases ak ON ak.knowledge_base_id = k.id
                    GROUP BY k.id, k.is_active, k.config
                    """
                )
            )
        ).mappings()
        for row in rows:
            config = row["config"] if isinstance(row["config"], dict) else None
            source_type = config.get("source_type") if config else None
            has_valid_source = isinstance(source_type, str) and bool(source_type.strip())
            is_verified = bool(
                row["is_active"]
                and has_valid_source
                and int(row["chunk_count"] or 0) > 0
                and int(row["assignment_count"] or 0) > 0
            )
            if is_verified:
                verified += 1
                continue
            if not config or not has_valid_source:
                rejected += 1
            else:
                quarantined += 1
            if apply_quarantine:
                await session.execute(
                    sa.text(
                        """
                        UPDATE knowledge_bases
                        SET is_active = CASE WHEN is_active THEN false ELSE is_active END,
                            source_index_empty = false,
                            extra_metadata = coalesce(extra_metadata, '{}'::jsonb)
                                || '{"creation_readiness":"quarantined"}'::jsonb,
                            updated_at = now()
                        WHERE id = CAST(:kb_id AS uuid)
                        """
                    ),
                    {"kb_id": row["id"]},
                )
        if apply_quarantine:
            await session.commit()
        else:
            await session.rollback()
    logger.info(
        "Historical knowledge-base readiness audit completed",
        event="knowledge_base_creation_readiness_audit",
        data={
            "verified": verified,
            "quarantined": quarantined,
            "rejected": rejected,
            "applied": apply_quarantine,
        },
    )
    return {"verified": verified, "quarantined": quarantined, "rejected": rejected}


async def _register_provisional_ledger(
    operation_id: uuid.UUID, attempt_id: str, target_kb_id: uuid.UUID, *, ownership: CreationWorkerOwnership
) -> None:
    async with get_async_session() as session:
        await lock_creation_worker_in_session(session, ownership, kb_id=target_kb_id)
        existing = (
            await session.execute(
                sa.select(KBCreationResourceLedgerModel).where(
                    KBCreationResourceLedgerModel.operation_id == operation_id,
                    KBCreationResourceLedgerModel.resource_type == "knowledge_base",
                    KBCreationResourceLedgerModel.resource_key == str(target_kb_id),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add_all(
                [
                    KBCreationResourceLedgerModel(
                        operation_id=operation_id,
                        attempt_id=uuid.UUID(attempt_id),
                        resource_type="knowledge_base",
                        resource_key=str(target_kb_id),
                        ownership="generated",
                        status="intended",
                    ),
                    KBCreationResourceLedgerModel(
                        operation_id=operation_id,
                        attempt_id=uuid.UUID(attempt_id),
                        resource_type="runtime_registration",
                        resource_key=str(target_kb_id),
                        ownership="generated",
                        status="intended",
                    ),
                ]
            )
            await session.commit()


async def finalize_ready_operation(operation_id: str, tenant_id: str) -> None:
    """Idempotently complete runtime registration after the DB publish fence."""
    operation = await _operation_context(operation_id, tenant_id)
    if operation.status != "ready":
        raise CreationConflictError("Only a ready operation can be finalized")
    from framework.knowledge.creation_runtime import assign_kb_to_main_agent, register_kb_in_registry
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = await KnowledgeBase.load_from_database(str(operation.target_kb_id))
    if kb is None:
        raise RuntimeError("Published knowledge base is unavailable for runtime finalization")
    try:
        await register_kb_in_registry(kb, strict=True)
        await assign_kb_to_main_agent(kb.id)
    except Exception:
        async with get_async_session() as session:
            await session.execute(
                sa.update(KBCreationResourceLedgerModel)
                .where(
                    KBCreationResourceLedgerModel.operation_id == operation.id,
                    KBCreationResourceLedgerModel.resource_type == "runtime_registration",
                )
                .values(status="failed", last_error_category="finalization_failed")
            )
            await session.commit()
        raise
    async with get_async_session() as session:
        await session.execute(
            sa.update(KBCreationResourceLedgerModel)
            .where(
                KBCreationResourceLedgerModel.operation_id == operation.id,
                KBCreationResourceLedgerModel.resource_type == "runtime_registration",
            )
            .values(status="present", verified_at=_now(), last_error_category=None)
        )
        await session.commit()
    from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

    invalidate_tenant_prompt_block_cache(tenant_id)
    try:
        await release_retained_inputs(operation_id, tenant_id)
    except RuntimeError:
        logger.warning(
            "Published KB retained-input cleanup remains pending",
            event="knowledge_base_creation_input_cleanup_pending",
            data={"operation_id": operation_id, "tenant": tenant_id},
        )


async def _mark_provisional_present(
    operation_id: uuid.UUID, target_kb_id: uuid.UUID, *, ownership: CreationWorkerOwnership
) -> None:
    async with get_async_session() as session:
        await lock_creation_worker_in_session(session, ownership, kb_id=target_kb_id)
        await session.execute(
            sa.update(KBCreationResourceLedgerModel)
            .where(
                KBCreationResourceLedgerModel.operation_id == operation_id,
                KBCreationResourceLedgerModel.resource_type == "knowledge_base",
                KBCreationResourceLedgerModel.resource_key == str(target_kb_id),
            )
            .values(status="present")
        )
        await session.commit()


async def process_kb_creation_job(*, job_id: str, operation_id: str, tenant_id: str) -> None:
    """Run one source-neutral creation attempt from durable manifests."""
    from framework.batch.job_store import mark_completed, mark_failed, mark_processing

    set_current_tenant(tenant_id)
    ownership = await mark_processing(job_id)
    if ownership is None:
        return
    lease_token = f"{job_id}:{uuid.uuid4()}"
    lease_acquired = False
    kb = None
    download_temp_dirs: list[Path] = []
    try:
        initial = await get_operation(operation_id, tenant_id)
        if initial["status"] == "ready":
            await finalize_ready_operation(operation_id, tenant_id)
            await mark_completed(ownership)
            return
        operation_response, settings = await lease_operation(operation_id, tenant_id, lease_token)
        lease_acquired = True
        creation_ownership = CreationWorkerOwnership(
            operation_id=uuid.UUID(operation_id),
            attempt_id=uuid.UUID(operation_response["attempt"]["id"]),
            tenant_id=tenant_id,
            lease_token=lease_token,
            job=ownership,
        )
        operation, manifests = await operation_execution_context(operation_id, tenant_id)
        from framework.budget.context import BudgetContext, budget_context_scope
        from framework.context.tool_context import service_principal_context

        raw_budget_context = (getattr(operation, "runtime_context", None) or {}).get("budget_context")
        if raw_budget_context is None:
            raise ValueError("Knowledge-base creation job is missing its trusted budget context")
        budget_context = BudgetContext.model_validate(raw_budget_context)
        runtime_scope_snapshot = _operation_runtime_scope_snapshot(operation)
        if strict_knowledge_base_creation_enabled() and _operation_owner_scope(operation) is None:
            raise CreationConflictError("Creation requires a scoped knowledge-base operation")
        if not manifests:
            raise ValueError("empty_source")
        source_paths: list[str] = []
        for manifest in manifests:
            if manifest.object_key:
                path = Path(manifest.object_key)
                if manifest.source_definition.get("storage") == "s3":
                    from framework.services.s3_service import get_s3_service

                    download_dir = Path(tempfile.mkdtemp(prefix="agentflow_kb_creation_"))
                    download_temp_dirs.append(download_dir)
                    path = Path(
                        await _run_with_lease_heartbeat(
                            get_s3_service(tenant_id).download_file(
                                manifest.object_key,
                                local_file_path=str(download_dir / f"{manifest.id}{path.suffix}"),
                            ),
                            operation_id,
                            tenant_id,
                            lease_token,
                            ownership,
                        )
                    )
                if not path.exists() or not path.is_file():
                    raise FileNotFoundError("retained source object is unavailable")
                if manifest.checksum_sha256:
                    digest_builder = hashlib.sha256()
                    with path.open("rb") as source_file:
                        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                            digest_builder.update(chunk)
                    digest = digest_builder.hexdigest()
                    if digest != manifest.checksum_sha256:
                        raise ValueError("retained source checksum mismatch")
                source_paths.append(str(path))
            else:
                source_url = manifest.source_definition.get("url")
                if isinstance(source_url, str):
                    from framework.knowledge.sources.url_safety import assert_url_fetch_allowed

                    source_paths.append(await assert_url_fetch_allowed(source_url))
        if not source_paths:
            raise ValueError("empty_source")

        from framework.knowledge.creation_runtime import (
            create_kb_instance,
            generate_and_persist_kb_description,
            prepare_creation_source,
            rebuild_provisional_kb,
        )

        create_settings = dict(settings)
        # Not a KnowledgeBase constructor argument — consumed by post-publish description generation.
        # Website operations never carry the key and never generate descriptions.
        enable_llm_enrichment = create_settings.pop("enable_llm_enrichment", True)
        file_sources = None
        if settings.get("source_type") not in {"url", "website"}:
            file_sources = {}
            for source_path, manifest in zip(source_paths, manifests, strict=True):
                file_sources[source_path] = prepare_creation_source(
                    kb_id=str(operation.target_kb_id),
                    source_path=source_path,
                    original_filename=manifest.source_definition.get("filename"),
                    media_type=manifest.media_type,
                )
        create_settings["source_paths"] = source_paths if file_sources is None else []
        create_settings["tenant"] = tenant_id
        create_settings["kb_id"] = str(operation.target_kb_id)
        create_settings["source_config"] = {
            **create_settings.get("source_config", {}),
            "processing_status": "processing",
        }
        if getattr(operation, "owner_provider", None) is not None:
            create_settings["owner_scope"] = ScopeRef(
                provider=operation.owner_provider,
                scope_type=operation.owner_scope_type,
                scope_id=operation.owner_scope_id,
            )
        kb = create_kb_instance(**create_settings)
        await _register_provisional_ledger(
            operation.id, operation_response["attempt"]["id"], operation.target_kb_id, ownership=creation_ownership
        )
        await kb.save_to_database(is_active=False, creation_ownership=creation_ownership)
        await _mark_provisional_present(operation.id, operation.target_kb_id, ownership=creation_ownership)

        source_type = str(settings.get("source_type") or operation.source_type)
        # Durable jobs do not inherit request ContextVars. Bind the same
        # tenant-scoped service principal used by other background workers so
        # embedding admission and usage accounting receive the operation's
        # tenant, while preserving its snapshotted scoped budget attribution.
        with (
            service_principal_context(
                tenant_id,
                runtime_budget_context=budget_context,
                runtime_scope_snapshot=runtime_scope_snapshot,
            ),
            budget_context_scope(budget_context),
        ):
            resource_lease = await claim_generated_resources(creation_ownership, kb_id=operation.target_kb_id)
            rebuild = (
                rebuild_provisional_kb(kb, file_sources=file_sources, creation_ownership=creation_ownership)
                if file_sources is not None
                else rebuild_provisional_kb(kb, creation_ownership=creation_ownership)
            )
            await run_with_generated_resource_heartbeat(
                _run_with_lease_heartbeat(rebuild, operation_id, tenant_id, lease_token, ownership), resource_lease
            )
        await advance_worker_stage(operation_id, tenant_id, lease_token, "validating")
        await advance_worker_stage(operation_id, tenant_id, lease_token, "publishing")
        await publish_operation(operation_id, tenant_id, lease_token, ownership=creation_ownership)

        if source_type != "website" and enable_llm_enrichment and not settings["description"].strip():
            try:
                file_names = [manifest.source_definition["filename"] for manifest in manifests]
                await generate_and_persist_kb_description(
                    kb,
                    file_names=file_names,
                    tenant_id=tenant_id,
                    budget_context=budget_context,
                )
            except Exception:  # noqa: BLE001 - the KB is already published; description enrichment is best-effort
                logger.warning(
                    "Failed to auto-generate description for published knowledge base",
                    event="knowledge_base_creation_description_generation_failed",
                    data={"kb_id": str(kb.id), "tenant": tenant_id},
                    exc_info=True,
                )

        await finalize_ready_operation(operation_id, tenant_id)
        if not await mark_completed(ownership):
            logger.warning(
                "KB creation published but batch completion was fenced",
                event="knowledge_base_creation_batch_completion_fenced",
                data={"operation_id": operation_id, "job_id": job_id},
            )
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - terminalization and compensation must cover every dependency.
        diagnostic_ref = uuid.uuid4().hex
        from framework.llm.litellm_service import BudgetEnforcementUnavailable, BudgetLimitReached, RunBudgetReached

        category = (
            "budget_unavailable"
            if isinstance(exc, BudgetEnforcementUnavailable)
            else "budget_exceeded"
            if isinstance(exc, (BudgetLimitReached, RunBudgetReached))
            else "empty_source"
            if str(exc) == "empty_source"
            else "processing_failed"
        )
        logger.error(
            "Durable knowledge-base creation failed",
            event="knowledge_base_creation_failed",
            data={
                "operation_id": operation_id,
                "job_id": job_id,
                "tenant": tenant_id,
                "diagnostic_ref": diagnostic_ref,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
        try:
            current = await get_operation(operation_id, tenant_id)
            if current["status"] == "ready":
                try:
                    await finalize_ready_operation(operation_id, tenant_id)
                except Exception:  # noqa: BLE001 - scheduled recovery owns subsequent finalization replay.
                    await mark_failed(ownership, f"creation finalization failed ({diagnostic_ref})")
                    return
                await mark_completed(ownership)
                return
            if not lease_acquired:
                if current["status"] == "cleanup_pending":
                    await compensate_operation(operation_id, tenant_id)
                await mark_failed(ownership, f"creation failed ({diagnostic_ref})")
                return
            if current["status"] in EXECUTION_STATUSES:
                await fail_operation(
                    operation_id,
                    tenant_id,
                    category=category,
                    diagnostic_ref=diagnostic_ref,
                    retain_inputs=True,
                    expected_lease_token=lease_token,
                )
            await compensate_operation(operation_id, tenant_id, expected_lease_token=lease_token)
        except Exception as cleanup_exc:  # noqa: BLE001 - preserve cleanup_pending for scheduled recovery.
            logger.error(
                "Knowledge-base creation cleanup remains pending",
                event="knowledge_base_creation_cleanup_pending",
                data={
                    "operation_id": operation_id,
                    "job_id": job_id,
                    "diagnostic_ref": diagnostic_ref,
                    "error_type": type(cleanup_exc).__name__,
                },
                exc_info=True,
            )
        await mark_failed(ownership, f"creation failed ({diagnostic_ref})")
    finally:
        for download_temp_dir in download_temp_dirs:
            shutil.rmtree(download_temp_dir, ignore_errors=True)


__all__ = [
    "CreationConflictError",
    "CreationLimitError",
    "CreationNotFoundError",
    "ManifestInput",
    "RETAINED_INPUT_ALREADY_PRESENT",
    "RETAINED_INPUT_UPLOAD_RENEW_SECONDS",
    "advance_worker_stage",
    "audit_legacy_kb_readiness",
    "begin_operation",
    "begin_operation_with_status",
    "cancel_operation",
    "claim_retained_input_upload",
    "complete_cleanup",
    "compensate_operation",
    "creation_operations_enabled",
    "dismiss_operation",
    "fail_operation",
    "finalize_ready_operation",
    "finalize_staging_operation",
    "finish_retained_input_upload",
    "get_operation",
    "get_operation_owner_id",
    "lease_operation",
    "list_operations",
    "operation_execution_context",
    "publish_operation",
    "release_retained_inputs",
    "renew_retained_input_upload",
    "process_kb_creation_job",
    "recover_creation_operations",
    "request_fingerprint",
    "retry_operation",
    "serialize_operation",
    "submit_operation",
]
