from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.knowledge import creation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Session:
    def __init__(self, results: list[object] | None = None) -> None:
        self.added: list[object] = []
        self.results = iter(results or [])

    def add(self, value: object) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        return None

    async def execute(self, _statement):
        return next(self.results, None)

    def expunge(self, _value: object) -> None:
        return None


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self._session = session

    async def __aenter__(self) -> _Session:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _ScalarResult:
    def __init__(self, value: object) -> None:
        self.value = value

    def scalar_one(self) -> object:
        return self.value


class _ScalarListResult:
    def __init__(self, values: list[object]) -> None:
        self.values = values

    def scalars(self):
        return self

    def all(self) -> list[object]:
        return self.values


def _operation(*, status: str = "queued", version: int = 2, terminal_intent: str | None = None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        target_kb_id=uuid.uuid4(),
        name="Enterprise KB",
        source_type="file",
        status=status,
        terminal_intent=terminal_intent,
        retention_expires_at=None,
        dismissed_at=None,
        version=version,
        created_at=now,
        updated_at=now,
    )


def _attempt(*, status: str = "queued"):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        number=1,
        status=status,
        stage=status,
        progress_percent=5,
        version=1,
        completed_at=None,
        cancel_requested_at=None,
        safe_error_category=None,
        safe_error_message=None,
        diagnostic_ref=None,
        lease_token=None,
        lease_expires_at=None,
        heartbeat_at=None,
        updated_at=now,
        cleanup_retry_count=0,
    )


def test_forward_transition_is_monotonic_and_audited() -> None:
    session = _Session()
    operation = _operation()
    attempt = _attempt()

    creation._advance_locked(session, operation, attempt, "processing", actor_type="worker")

    assert operation.status == "processing"
    assert operation.version == 3
    assert attempt.status == "processing"
    assert attempt.progress_percent == 25
    assert len(session.added) == 1
    transition = session.added[0]
    assert transition.from_status == "queued"
    assert transition.to_status == "processing"


def test_forward_transition_records_action_idempotency_key_when_created() -> None:
    session = _Session()
    operation = _operation()
    attempt = _attempt()

    creation._advance_locked(
        session,
        operation,
        attempt,
        "cleanup_pending",
        actor_type="admin",
        action_idempotency_key="cancel-once",
    )

    assert session.added[0].action_idempotency_key == "cancel-once"


def test_transition_rejects_backward_and_stale_versions() -> None:
    session = _Session()
    operation = _operation(status="validating")
    attempt = _attempt(status="validating")

    with pytest.raises(creation.CreationConflictError, match="Cannot move"):
        creation._advance_locked(session, operation, attempt, "processing", actor_type="worker")
    with pytest.raises(creation.CreationConflictError, match="changed"):
        creation._advance_locked(
            session,
            operation,
            attempt,
            "publishing",
            actor_type="admin",
            expected_version=99,
        )


def test_failed_clean_transition_can_expire_retained_inputs() -> None:
    session = _Session()
    operation = _operation(status="failed_clean", terminal_intent="failed")
    attempt = _attempt(status="failed_clean")

    creation._advance_locked(session, operation, attempt, "expired", actor_type="recovery")

    assert operation.status == "expired"
    assert attempt.status == "expired"
    assert attempt.completed_at is not None


async def test_retry_respects_tenant_active_operation_budget(monkeypatch) -> None:
    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    session = _Session(results=[_ScalarResult(1)])
    monkeypatch.setattr(creation, "KB_CREATION_MAX_ACTIVE_PER_TENANT", 1)
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))

    with pytest.raises(creation.CreationLimitError, match="Too many active"):
        await creation.retry_operation(
            str(operation.id),
            "tenant-1",
            "user-1",
            operation.version,
            "retry-once",
        )

    assert session.added == []


async def test_successful_finalization_releases_retained_inputs_without_failing_on_delayed_cleanup(monkeypatch) -> None:
    from framework.knowledge import creation_runtime, knowledge_base
    from framework.prompts import block_registry

    operation = _operation(status="ready")
    kb = SimpleNamespace(id=str(operation.target_kb_id))
    session = _Session()
    release = AsyncMock(side_effect=RuntimeError("pending"))
    monkeypatch.setattr(creation, "_operation_context", AsyncMock(return_value=operation))
    monkeypatch.setattr(knowledge_base.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(creation_runtime, "register_kb_in_registry", AsyncMock())
    monkeypatch.setattr(creation_runtime, "assign_kb_to_main_agent", AsyncMock())
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "release_retained_inputs", release)
    monkeypatch.setattr(block_registry, "invalidate_tenant_prompt_block_cache", lambda _tenant_id: None)

    await creation.finalize_ready_operation(str(operation.id), "tenant-1")

    release.assert_awaited_once_with(str(operation.id), "tenant-1")


async def test_stranded_staging_can_reach_verified_failed_clean(monkeypatch) -> None:
    session = _Session()
    operation = _operation(status="staging")
    attempt = _attempt(status="staging")
    attempt.cleanup_retry_count = 0

    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))

    await creation.fail_operation(
        str(operation.id),
        "tenant-1",
        category="source_unavailable",
        diagnostic_ref="diagnostic-1",
        retain_inputs=False,
    )
    assert operation.status == "cleanup_pending"
    assert attempt.status == "cleanup_pending"

    await creation.complete_cleanup(str(operation.id), "tenant-1", verified=True)
    assert operation.status == "failed_clean"
    assert attempt.status == "failed_clean"


async def test_staging_cancel_records_intent_without_releasing_upload_custody(monkeypatch) -> None:
    session = _Session()
    operation = _operation(status="staging")
    attempt = _attempt(status="staging")
    initial_version = operation.version
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))

    result = await creation.cancel_operation(
        str(operation.id),
        "tenant-1",
        "user-1",
        initial_version,
        "cancel-staging-once",
    )

    assert result["status"] == "staging"
    assert operation.status == "staging"
    assert attempt.status == "staging"
    assert operation.terminal_intent == "cancelled"
    assert attempt.cancel_requested_at is not None
    assert operation.version == initial_version + 1
    assert session.added[0].from_status == "staging"
    assert session.added[0].to_status == "staging"
    assert session.added[0].action_idempotency_key == "cancel-staging-once"


async def test_cancelled_staging_finalization_marks_inputs_present_without_enqueuing(monkeypatch) -> None:
    operation = _operation(status="staging", terminal_intent="cancelled")
    attempt = _attempt(status="staging")
    attempt.cancel_requested_at = datetime.now(timezone.utc)
    object_key = "temp/kb_creation_operations/operation-1/sources/source.txt"
    persisted_manifest = SimpleNamespace(
        object_key=object_key,
        checksum_sha256=None,
        media_type=None,
        size_bytes=None,
        finalized_at=None,
    )
    session = _Session(results=[_ScalarListResult([persisted_manifest]), None])
    create_job = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "create_job_in_session", create_job)

    result = await creation.finalize_staging_operation(
        operation_id=str(operation.id),
        tenant_id="tenant-1",
        actor_id="user-1",
        manifests=[
            creation.ManifestInput(
                source_type="file",
                source_definition={"storage": "s3"},
                object_key=object_key,
                checksum_sha256="checksum",
                media_type="text/plain",
                size_bytes=42,
            )
        ],
    )

    assert result["status"] == "cleanup_pending"
    assert persisted_manifest.checksum_sha256 == "checksum"
    assert persisted_manifest.finalized_at is not None
    create_job.assert_not_awaited()


async def test_stranded_staging_delegates_input_cleanup_to_compensation(monkeypatch) -> None:
    session = _Session()
    operation = _operation(status="staging")
    attempt = _attempt(status="staging")
    attempt.updated_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    release = AsyncMock()
    compensate = AsyncMock(return_value={"status": "cleanup_pending"})
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "release_retained_inputs", release)
    monkeypatch.setattr(creation, "compensate_operation", compensate)

    result = await creation._recover_stranded_staging_operation(
        str(operation.id),
        "tenant-1",
        stale_before=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    assert result == {"status": "cleanup_pending"}
    assert operation.status == "cleanup_pending"
    assert attempt.status == "cleanup_pending"
    release.assert_not_awaited()
    compensate.assert_awaited_once_with(str(operation.id), "tenant-1")


@pytest.mark.parametrize(
    ("status", "updated_at"),
    [
        ("queued", datetime.now(timezone.utc) - timedelta(minutes=10)),
        ("staging", datetime.now(timezone.utc)),
    ],
)
async def test_stranded_staging_recovery_revalidates_state_before_cleanup(
    monkeypatch,
    status,
    updated_at,
) -> None:
    session = _Session()
    operation = _operation(status=status)
    attempt = _attempt(status=status)
    attempt.updated_at = updated_at
    release = AsyncMock()
    compensate = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "release_retained_inputs", release)
    monkeypatch.setattr(creation, "compensate_operation", compensate)

    result = await creation._recover_stranded_staging_operation(
        str(operation.id),
        "tenant-1",
        stale_before=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    assert result["status"] == status
    assert operation.status == status
    assert attempt.status == status
    release.assert_not_awaited()
    compensate.assert_not_awaited()


async def test_recovery_counts_only_operations_transitioned_to_expired(monkeypatch) -> None:
    class _Scalars(list):
        def all(self):
            return self

    class _Result:
        def __init__(self, values):
            self.values = _Scalars(values)

        def scalars(self):
            return self.values

    operation = _operation(status="escalated")
    session = _Session(
        results=[
            _Result([]),
            _Result([]),
            _Result([operation.id]),
            _Result([]),
            _Result([]),
            _Result([]),
        ]
    )
    release = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "release_retained_inputs", release)

    result = await creation.recover_creation_operations("tenant-1")

    assert result["expired"] == 0
    release.assert_awaited_once_with(str(operation.id), "tenant-1")


async def test_failure_rejects_a_replaced_worker_lease(monkeypatch) -> None:
    session = _Session()
    operation = _operation(status="processing")
    attempt = _attempt(status="processing")
    attempt.lease_token = "replacement-lease"

    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))

    with pytest.raises(creation.CreationConflictError, match="lease was replaced"):
        await creation.fail_operation(
            str(operation.id),
            "tenant-1",
            category="processing_failed",
            diagnostic_ref="diagnostic-1",
            expected_lease_token="stale-lease",
        )

    assert operation.status == "processing"
    assert attempt.status == "processing"


@pytest.mark.parametrize("terminal_intent", ["cancelled", "failed"])
async def test_compensation_requires_input_cleanup_when_retention_is_disabled(monkeypatch, terminal_intent) -> None:
    session = _Session()
    operation = _operation(status="cleanup_pending", terminal_intent=terminal_intent)
    operation.settings = {}
    attempt = _attempt(status="cleanup_pending")
    attempt.lease_token = "lease-1"
    kb = SimpleNamespace(_id=None)
    cleanup_result = SimpleNamespace(verified=True)

    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "release_retained_inputs", AsyncMock(side_effect=RuntimeError("pending")))
    complete_cleanup = AsyncMock(return_value={"status": "cleanup_pending"})
    monkeypatch.setattr(creation, "complete_cleanup", complete_cleanup)

    from framework.knowledge import creation_runtime, kb_lifecycle

    monkeypatch.setattr(creation_runtime, "create_kb_instance", lambda **_settings: kb)
    monkeypatch.setattr(kb_lifecycle, "delete_kb_resources", AsyncMock(return_value=cleanup_result))

    await creation.compensate_operation(
        str(operation.id),
        "tenant-1",
        expected_lease_token="lease-1",
    )

    creation.release_retained_inputs.assert_awaited_once_with(str(operation.id), "tenant-1")
    complete_cleanup.assert_awaited_once_with(
        str(operation.id),
        "tenant-1",
        verified=False,
        error_category="cleanup_delayed",
    )


def test_stale_cancelled_attempt_moves_to_cleanup_instead_of_requeue() -> None:
    session = _Session()
    operation = _operation(status="processing", terminal_intent="cancelled")
    attempt = _attempt(status="processing")

    assert creation._recover_cancelled_stale_attempt_locked(session, operation, attempt)
    assert operation.status == "cleanup_pending"
    assert attempt.status == "cleanup_pending"
    assert session.added[0].outcome_code == "cancel_requested"


async def test_lease_rejects_queued_attempt_with_cancellation_intent(monkeypatch) -> None:
    session = _Session()
    operation = _operation(status="queued", terminal_intent="cancelled")
    operation.runtime_context = {"version": 1}
    attempt = _attempt(status="queued")

    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))

    with pytest.raises(creation.CreationConflictError, match="cancelled"):
        await creation.lease_operation(str(operation.id), "tenant-1", "lease-1")

    assert attempt.status == "queued"


def test_operation_envelope_hides_provisional_id_and_server_authors_actions() -> None:
    operation = _operation(status="processing")
    attempt = _attempt(status="processing")

    payload = creation.serialize_operation(operation, attempt)

    assert "knowledge_base_id" not in payload
    assert payload["allowed_actions"] == ["cancel"]
    assert set(payload) == {
        "id",
        "name",
        "source_type",
        "status",
        "terminal_intent",
        "attempt",
        "allowed_actions",
        "safe_error",
        "retention_expires_at",
        "version",
        "created_at",
        "updated_at",
    }

    operation.status = "failed_clean"
    operation.terminal_intent = "failed"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    attempt.status = "failed_clean"
    attempt.stage = "failed_clean"
    assert creation.serialize_operation(operation, attempt)["allowed_actions"] == ["retry", "dismiss"]


def test_staging_operation_advertises_cancel_action() -> None:
    operation = _operation(status="staging")
    attempt = _attempt(status="staging")

    assert creation.serialize_operation(operation, attempt)["allowed_actions"] == ["cancel"]


def test_ready_envelope_is_the_only_one_that_exposes_kb_id() -> None:
    operation = _operation(status="ready")
    attempt = _attempt(status="ready")
    attempt.progress_percent = 100

    payload = creation.serialize_operation(operation, attempt)

    assert payload["knowledge_base_id"] == str(operation.target_kb_id)
    assert payload["allowed_actions"] == []


def test_request_fingerprint_is_order_independent_but_input_sensitive() -> None:
    assert creation.request_fingerprint({"name": "A", "settings": {"b": 2, "a": 1}}) == creation.request_fingerprint(
        {"settings": {"a": 1, "b": 2}, "name": "A"}
    )
    assert creation.request_fingerprint({"name": "A"}) != creation.request_fingerprint({"name": "B"})
