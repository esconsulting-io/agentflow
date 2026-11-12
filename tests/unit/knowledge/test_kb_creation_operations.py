from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError
import pytest

from framework.knowledge import creation, creation_ownership

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Session:
    def __init__(self, results: list[object] | None = None) -> None:
        self.added: list[object] = []
        self.results = iter(results or [])

    def add(self, value: object) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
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

    def scalar_one_or_none(self) -> object:
        return self.value


class _ScalarListResult:
    def __init__(self, values: list[object]) -> None:
        self.values = values

    def scalars(self):
        return self

    def all(self) -> list[object]:
        return self.values

    def __iter__(self):
        return iter(self.values)


def _operation(*, status: str = "queued", version: int = 2, terminal_intent: str | None = None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        target_kb_id=uuid.uuid4(),
        name="Enterprise KB",
        source_type="file",
        owner_protocol_version=1,
        owner_provider="fabrikam",
        owner_scope_type="product",
        owner_scope_id="product-1",
        status=status,
        terminal_intent=terminal_intent,
        retention_expires_at=None,
        dismissed_at=None,
        version=version,
        created_at=now,
        updated_at=now,
        runtime_context={"version": 1, "runtime_scope_snapshot": None},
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


class _CapturingSession(_Session):
    def __init__(self, results: list[object] | None = None) -> None:
        super().__init__(results)
        self.statements: list[object] = []

    async def execute(self, statement):
        self.statements.append(statement)
        return next(self.results, None)


async def test_locked_creation_reads_refresh_identity_mapped_rows() -> None:
    operation = _operation()
    attempt = _attempt()
    session = _CapturingSession([_ScalarOneOrNone(operation), _ScalarOneOrNone(attempt)])

    assert await creation._load_operation(session, operation.id, "tenant-1", lock=True) is operation
    assert await creation._latest_attempt(session, operation.id, lock=True) is attempt

    assert all(statement.get_execution_options().get("populate_existing") is True for statement in session.statements)
    assert all(statement._for_update_arg is not None for statement in session.statements)  # noqa: SLF001


async def test_list_operations_applies_creator_scope_in_sql(monkeypatch) -> None:
    session = _CapturingSession([_ScalarListResult([]), _ScalarListResult([])])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    items, next_cursor = await creation.list_operations("tenant-1", created_by_user_id="user-1")

    assert items == []
    assert next_cursor is None
    where_sql = str(session.statements[0].whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert "created_by_user_id" in where_sql
    assert "'user-1'" in where_sql


async def test_list_operations_without_creator_scope_stays_tenant_wide(monkeypatch) -> None:
    session = _CapturingSession([_ScalarListResult([]), _ScalarListResult([])])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    await creation.list_operations("tenant-1")

    where_sql = str(session.statements[0].whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert "created_by_user_id" not in where_sql


async def test_list_operations_applies_owner_scope_before_paging(monkeypatch) -> None:
    session = _CapturingSession([_ScalarListResult([]), _ScalarListResult([])])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    await creation.list_operations(
        "tenant-1",
        owner_scope=("fabrikam", "hq", "hq-1"),
        enforce_owner_scope=True,
    )

    where_sql = str(session.statements[0].whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert "owner_provider" in where_sql
    assert "owner_scope_type" in where_sql
    assert "owner_scope_id" in where_sql
    assert "'fabrikam'" in where_sql
    assert "'hq-1'" in where_sql


async def test_list_operations_enforces_ownerless_namespace_when_scope_is_omitted(monkeypatch) -> None:
    session = _CapturingSession([_ScalarListResult([]), _ScalarListResult([])])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    await creation.list_operations("tenant-1", owner_scope=None, enforce_owner_scope=True)

    where_sql = str(session.statements[0].whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert "owner_provider IS NULL" in where_sql
    assert "owner_scope_type IS NULL" in where_sql
    assert "owner_scope_id IS NULL" in where_sql


async def test_get_operation_owner_id_raises_not_found_for_missing_row(monkeypatch) -> None:
    class _ScalarOneOrNone:
        def __init__(self, value: object) -> None:
            self.value = value

        def scalar_one_or_none(self) -> object:
            return self.value

    session = _CapturingSession([_ScalarOneOrNone("user-1")])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    assert await creation.get_operation_owner_id(str(uuid.uuid4()), "tenant-1") == "user-1"

    session = _CapturingSession([_ScalarOneOrNone(None)])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    with pytest.raises(creation.CreationNotFoundError):
        await creation.get_operation_owner_id(str(uuid.uuid4()), "tenant-1")


async def test_retry_respects_tenant_active_operation_budget(monkeypatch) -> None:
    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.source_type = "website"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    manifest = SimpleNamespace(object_key="temp/op/sources/source.txt")
    session = _Session(results=[_ScalarListResult([manifest]), _ScalarResult(1)])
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


async def test_retry_rejects_missing_retained_source_object(monkeypatch) -> None:
    from framework.services import s3_service

    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.source_type = "files"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    manifest = SimpleNamespace(object_key="temp/op/sources/source.txt")
    session = _Session(results=[_ScalarListResult([manifest])])
    storage = SimpleNamespace(
        bucket_name="tenant-bucket",
        list_files=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: storage)

    with pytest.raises(creation.CreationConflictError, match="Retained inputs expired"):
        await creation.retry_operation(
            str(operation.id),
            "tenant-1",
            "user-1",
            operation.version,
            "retry-once",
        )

    storage.list_files.assert_awaited_once_with(
        f"temp/kb_creation_operations/{operation.id}/",
        max_keys=2,
    )
    assert session.added == []


async def test_retry_accepts_present_retained_source_objects_with_one_bounded_listing(monkeypatch) -> None:
    from framework.services import s3_service

    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.source_type = "files"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    manifest = SimpleNamespace(object_key=f"temp/kb_creation_operations/{operation.id}/sources/source.txt")
    session = _Session(
        results=[
            _ScalarListResult([manifest]),
            _ScalarResult(0),
            _ScalarListResult([manifest]),
        ]
    )
    storage = SimpleNamespace(
        bucket_name="tenant-bucket",
        list_files=AsyncMock(return_value=[{"key": manifest.object_key}]),
    )
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))
    monkeypatch.setattr(creation, "create_job_in_session", AsyncMock())
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: storage)

    result = await creation.retry_operation(
        str(operation.id),
        "tenant-1",
        "user-1",
        operation.version,
        "retry-once",
    )

    assert result["status"] == "queued"
    storage.list_files.assert_awaited_once_with(
        f"temp/kb_creation_operations/{operation.id}/",
        max_keys=2,
    )


@pytest.mark.parametrize(
    ("error_code", "status_code", "expected_retryable"),
    [
        ("AccessDenied", 403, False),
        ("SlowDown", 503, True),
    ],
)
async def test_retry_classifies_retained_input_storage_failures(
    monkeypatch,
    error_code,
    status_code,
    expected_retryable,
) -> None:
    from framework.services import s3_service

    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.source_type = "files"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    manifest = SimpleNamespace(object_key=f"temp/kb_creation_operations/{operation.id}/sources/source.txt")
    session = _Session(results=[_ScalarListResult([manifest])])
    error = ClientError(
        {
            "Error": {"Code": error_code, "Message": "fake"},
            "ResponseMetadata": {"HTTPStatusCode": status_code},
        },
        "ListObjectsV2",
    )
    storage = SimpleNamespace(
        bucket_name="tenant-bucket",
        list_files=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: storage)

    with pytest.raises(s3_service.TenantStorageUnavailable) as caught:
        await creation.retry_operation(
            str(operation.id),
            "tenant-1",
            "user-1",
            operation.version,
            "retry-once",
        )

    assert caught.value.retryable is expected_retryable
    assert session.added == []


async def test_retry_maps_retained_input_transport_failure_to_retryable_storage_error(monkeypatch) -> None:
    from framework.services import s3_service

    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.source_type = "files"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    manifest = SimpleNamespace(object_key=f"temp/kb_creation_operations/{operation.id}/sources/source.txt")
    session = _Session(results=[_ScalarListResult([manifest])])
    storage = SimpleNamespace(
        bucket_name="tenant-bucket",
        list_files=AsyncMock(side_effect=EndpointConnectionError(endpoint_url="http://s3.invalid")),
    )
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: storage)

    with pytest.raises(s3_service.TenantStorageUnavailable) as caught:
        await creation.retry_operation(
            str(operation.id),
            "tenant-1",
            "user-1",
            operation.version,
            "retry-once",
        )

    assert caught.value.retryable is True
    assert session.added == []


async def test_retry_maps_missing_credentials_to_nonretryable_storage_error(monkeypatch) -> None:
    from framework.services import s3_service

    operation = _operation(status="failed_clean", terminal_intent="failed")
    operation.source_type = "files"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    attempt = _attempt(status="failed_clean")
    manifest = SimpleNamespace(object_key=f"temp/kb_creation_operations/{operation.id}/sources/source.txt")
    session = _Session(results=[_ScalarListResult([manifest])])
    storage = SimpleNamespace(
        bucket_name="tenant-bucket",
        list_files=AsyncMock(side_effect=NoCredentialsError()),
    )
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "_action_was_replayed", AsyncMock(return_value=False))
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: storage)

    with pytest.raises(s3_service.TenantStorageUnavailable) as caught:
        await creation.retry_operation(
            str(operation.id),
            "tenant-1",
            "user-1",
            operation.version,
            "retry-once",
        )

    assert caught.value.retryable is False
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


async def test_file_failure_retry_window_never_outlives_storage_retention(monkeypatch) -> None:
    from framework.services.s3_service import _temporary_object_retention_days

    session = _Session()
    operation = _operation(status="processing")
    operation.source_type = "files"
    operation.created_at = datetime.now(timezone.utc) - timedelta(days=3)
    attempt = _attempt(status="processing")
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))

    await creation.fail_operation(
        str(operation.id),
        "tenant-1",
        category="processing_failed",
        diagnostic_ref="diagnostic-1",
    )

    retry_deadline = operation.created_at + timedelta(days=creation.KB_CREATION_RETENTION_DAYS)
    assert operation.retention_expires_at == retry_deadline
    storage_deadline = operation.created_at + timedelta(
        days=_temporary_object_retention_days(creation.KB_CREATION_RETENTION_DAYS)
    )
    assert operation.retention_expires_at < storage_deadline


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
    ("status", "age"),
    [
        ("queued", timedelta(minutes=10)),
        ("staging", timedelta()),
    ],
)
async def test_stranded_staging_recovery_revalidates_state_before_cleanup(
    monkeypatch,
    status,
    age,
) -> None:
    now = datetime.now(timezone.utc)
    session = _Session()
    operation = _operation(status=status)
    attempt = _attempt(status=status)
    attempt.updated_at = now - age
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
        stale_before=now - timedelta(minutes=5),
    )

    assert result["status"] == status
    assert operation.status == status
    assert attempt.status == status
    release.assert_not_awaited()
    compensate.assert_not_awaited()


def _recovery_scan_results(
    *,
    stale: list[object] | None = None,
    expiring: list[object] | None = None,
) -> list[_ScalarListResult]:
    return [
        _ScalarListResult(stale or []),
        _ScalarListResult([]),
        _ScalarListResult(expiring or []),
        _ScalarListResult([]),
        _ScalarListResult([]),
        _ScalarListResult([]),
    ]


async def test_recovery_counts_only_operations_transitioned_to_expired(monkeypatch) -> None:
    operation = _operation(status="escalated")
    session = _Session(results=_recovery_scan_results(expiring=[operation.id]))
    release = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "release_retained_inputs", release)

    result = await creation.recover_creation_operations("tenant-1")

    assert result["expired"] == 0
    release.assert_awaited_once_with(str(operation.id), "tenant-1")


async def test_recovery_requeues_stranded_queued_attempt(monkeypatch) -> None:
    operation = _operation(status="queued")
    operation.created_by_user_id = "user-1"
    attempt = _attempt(status="queued")
    attempt.operation_id = operation.id
    attempt.updated_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    session = _Session(results=_recovery_scan_results(stale=[operation]))
    create_job = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "create_job_in_session", create_job)

    result = await creation.recover_creation_operations("tenant-1")

    assert result["recovered"] == 1
    assert attempt.status == "queued"
    assert attempt.version == 2
    assert operation.version == 3
    transition = session.added[0]
    assert transition.from_status == "queued"
    assert transition.to_status == "queued"
    assert transition.actor_type == "recovery"
    assert transition.outcome_code == "stale_queue_requeued"
    create_job.assert_awaited_once()
    assert create_job.await_args.kwargs["job_id"] == f"kb_create_{operation.id}_1_recovery_2"
    assert "idempotency_key" not in create_job.await_args.kwargs


async def test_recovery_discards_legacy_attempt_without_reconstructable_runtime_scope(monkeypatch) -> None:
    operation = _operation(status="queued")
    operation.created_by_user_id = "user-1"
    operation.runtime_context = {"version": 1}
    attempt = _attempt(status="queued")
    attempt.operation_id = operation.id
    attempt.updated_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    session = _Session(results=_recovery_scan_results(stale=[operation]))
    create_job = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "create_job_in_session", create_job)

    result = await creation.recover_creation_operations("tenant-1")

    assert result["recovered"] == 1
    assert attempt.status == "cleanup_pending"
    assert operation.status == "cleanup_pending"
    assert session.added[0].outcome_code == "legacy_runtime_scope_unavailable"
    create_job.assert_not_awaited()


async def test_recovery_requeues_lease_expired_attempt(monkeypatch) -> None:
    operation = _operation(status="processing")
    operation.created_by_user_id = "user-1"
    attempt = _attempt(status="processing")
    attempt.operation_id = operation.id
    attempt.lease_token = "worker-lease"
    attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    session = _Session(results=_recovery_scan_results(stale=[operation]))
    create_job = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "create_job_in_session", create_job)

    result = await creation.recover_creation_operations("tenant-1")

    assert result["recovered"] == 1
    assert attempt.status == "queued"
    assert attempt.stage == "queued"
    assert attempt.lease_token is None
    assert attempt.lease_expires_at is None
    assert operation.status == "queued"
    transition = session.added[0]
    assert transition.from_status == "processing"
    assert transition.to_status == "queued"
    assert transition.outcome_code == "stale_lease_requeued"
    assert create_job.await_args.kwargs["job_id"] == f"kb_create_{operation.id}_1_recovery_2"


async def test_recovery_moves_cancelled_stranded_queued_attempt_to_cleanup(monkeypatch) -> None:
    operation = _operation(status="queued", terminal_intent="cancelled")
    attempt = _attempt(status="queued")
    attempt.operation_id = operation.id
    attempt.updated_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    session = _Session(results=_recovery_scan_results(stale=[operation]))
    create_job = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "create_job_in_session", create_job)

    result = await creation.recover_creation_operations("tenant-1")

    assert result["recovered"] == 0
    assert attempt.status == "cleanup_pending"
    assert operation.status == "cleanup_pending"
    assert session.added[0].outcome_code == "cancel_requested"
    create_job.assert_not_awaited()


async def test_delete_retained_input_rejects_unknown_storage(tmp_path) -> None:
    local_file = tmp_path / "retained.txt"
    local_file.write_text("data")
    manifest = SimpleNamespace(
        id=uuid.uuid4(),
        object_key=str(local_file),
        source_definition={"storage": "local"},
    )

    with pytest.raises(RuntimeError, match="Unsupported retained-input storage"):
        await creation._delete_retained_input(manifest, "tenant-1")

    assert local_file.exists()


async def test_retained_input_upload_claim_is_a_short_committed_lease(monkeypatch) -> None:
    session = _CapturingSession([_ScalarResult(uuid.uuid4())])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    token = await creation.claim_retained_input_upload(
        "00000000-0000-0000-0000-000000000001",
        "tenant-1",
        "temp/kb_creation_operations/operation-1/sources/source.txt",
    )

    compiled = session.statements[0].compile()
    sql = str(compiled)
    assert token is not None
    assert "UPDATE kb_creation_resource_ledger" in sql
    assert "kb_creation_resource_ledger.status = " in sql
    assert "kb_creation_resource_ledger.upload_lease_expires_at < " in sql
    assert "EXISTS" in sql
    assert "tenant-1" in compiled.params.values()


async def test_retained_input_upload_claim_skips_content_already_present(monkeypatch) -> None:
    ledger = SimpleNamespace(status="present", upload_lease_token=None)
    session = _CapturingSession([_ScalarResult(None), _ScalarResult(ledger)])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    claim = await creation.claim_retained_input_upload(
        "00000000-0000-0000-0000-000000000001",
        "tenant-1",
        "temp/kb_creation_operations/operation-1/sources/source.txt",
    )

    assert claim == creation.RETAINED_INPUT_ALREADY_PRESENT


async def test_retained_input_upload_renewal_heartbeats_staging_attempt(monkeypatch) -> None:
    session = _CapturingSession([_ScalarResult(uuid.uuid4())])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    renewed = await creation.renew_retained_input_upload(
        "00000000-0000-0000-0000-000000000001",
        "tenant-1",
        "temp/kb_creation_operations/operation-1/sources/source.txt",
        "lease-1",
    )

    assert renewed
    assert len(session.statements) == 2
    assert "upload_lease_expires_at" in str(session.statements[0])
    assert "upload_lease_expires_at > " in str(session.statements[0])
    assert "heartbeat_at" in str(session.statements[1])


@pytest.mark.parametrize(
    ("status", "succeeded", "executor_settled", "expected", "expected_status", "keeps_lease"),
    [
        ("uploading", True, False, True, "present", False),
        ("uploading", False, False, None, "uploading", True),
        ("uploading", False, True, False, "intended", False),
        ("cleanup_pending", True, False, False, "cleanup_pending", False),
        ("present", True, False, True, "present", False),
        ("present", False, False, True, "present", False),
    ],
)
async def test_retained_input_upload_finish_fences_custody(
    monkeypatch,
    status: str,
    succeeded: bool,
    executor_settled: bool,
    expected: bool | None,
    expected_status: str,
    keeps_lease: bool,
) -> None:
    ledger = SimpleNamespace(
        status=status,
        upload_lease_token="lease-1",
        upload_lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    session = _CapturingSession([_ScalarResult(ledger)])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    accepted = await creation.finish_retained_input_upload(
        "00000000-0000-0000-0000-000000000001",
        "tenant-1",
        "temp/kb_creation_operations/operation-1/sources/source.txt",
        "lease-1",
        succeeded=succeeded,
        executor_settled=executor_settled,
    )

    assert accepted is expected
    assert ledger.status == expected_status
    assert (ledger.upload_lease_token is not None) is keeps_lease
    assert (ledger.upload_lease_expires_at is not None) is keeps_lease


@pytest.mark.parametrize("status", ["intended", "uploading", "present"])
async def test_upload_finish_does_not_disturb_a_replacement_lease(monkeypatch, status: str) -> None:
    ledger = SimpleNamespace(
        status=status,
        upload_lease_token="replacement-lease" if status != "intended" else None,
        upload_lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    session = _CapturingSession([_ScalarResult(ledger)])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))

    accepted = await creation.finish_retained_input_upload(
        "00000000-0000-0000-0000-000000000001",
        "tenant-1",
        "temp/kb_creation_operations/operation-1/sources/source.txt",
        "expired-lease",
        succeeded=True,
    )

    assert accepted is None
    assert ledger.status == status


async def test_retained_input_release_batches_database_work_around_external_deletes(monkeypatch) -> None:
    events: list[str] = []
    operation = _operation(status="ready")
    manifests = [
        SimpleNamespace(
            id=uuid.uuid4(),
            object_key=f"temp/kb_creation_operations/operation-1/sources/source-{index}.txt",
        )
        for index in range(3)
    ]

    class _OrderedSession(_CapturingSession):
        async def commit(self) -> None:
            events.append("commit")

    fence_session = _OrderedSession([_ScalarListResult([])])
    settlement_session = _OrderedSession()
    sessions = iter([fence_session, settlement_session])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(next(sessions)))
    monkeypatch.setattr(
        creation,
        "operation_execution_context",
        AsyncMock(return_value=(operation, manifests)),
    )

    async def _delete(manifest, _tenant_id) -> None:
        events.append(f"delete:{manifest.object_key}")

    monkeypatch.setattr(creation, "_delete_retained_input", _delete)

    await creation.release_retained_inputs(str(operation.id), "tenant-1")

    assert events == ["commit", *(f"delete:{manifest.object_key}" for manifest in manifests), "commit"]
    assert len(fence_session.statements) == 1
    assert len(settlement_session.statements) == 2


async def test_retained_input_release_records_only_failed_deletes_for_retry(monkeypatch) -> None:
    operation = _operation(status="ready")
    succeeded = SimpleNamespace(id=uuid.uuid4(), object_key="temp/operation/succeeded.txt")
    failed = SimpleNamespace(id=uuid.uuid4(), object_key="temp/operation/failed.txt")
    fence_session = _CapturingSession([_ScalarListResult([])])
    settlement_session = _CapturingSession()
    sessions = iter([fence_session, settlement_session])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(next(sessions)))
    monkeypatch.setattr(
        creation,
        "operation_execution_context",
        AsyncMock(return_value=(operation, [succeeded, failed])),
    )

    async def _delete(manifest, _tenant_id) -> None:
        if manifest.id == failed.id:
            raise RuntimeError("object store unavailable")

    monkeypatch.setattr(creation, "_delete_retained_input", _delete)

    with pytest.raises(RuntimeError, match="retained inputs"):
        await creation.release_retained_inputs(str(operation.id), "tenant-1")

    assert len(settlement_session.statements) == 3
    deleted_manifest_update, absent_ledger_update, failed_ledger_update = settlement_session.statements
    assert [succeeded.id] in deleted_manifest_update.compile().params.values()
    assert [succeeded.object_key] in absent_ledger_update.compile().params.values()
    failed_params = failed_ledger_update.compile().params
    assert [failed.object_key] in failed_params.values()
    assert "cleanup_pending" in failed_params.values()
    assert "input_cleanup_delayed" in failed_params.values()


async def test_retained_input_release_defers_while_upload_lease_is_live(monkeypatch) -> None:
    operation = _operation(status="cleanup_pending")
    manifest = SimpleNamespace(id=uuid.uuid4(), object_key="temp/operation/source.txt")
    ledger = SimpleNamespace(
        resource_key=manifest.object_key,
        status="uploading",
        upload_lease_token="lease-1",
        upload_lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        last_error_category=None,
    )
    session = _CapturingSession([_ScalarListResult([ledger])])
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(
        creation,
        "operation_execution_context",
        AsyncMock(return_value=(operation, [manifest])),
    )
    delete_input = AsyncMock()
    monkeypatch.setattr(creation, "_delete_retained_input", delete_input)

    with pytest.raises(RuntimeError, match="retained inputs"):
        await creation.release_retained_inputs(str(operation.id), "tenant-1")

    assert ledger.status == "cleanup_pending"
    assert ledger.upload_lease_token == "lease-1"
    delete_input.assert_not_awaited()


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


@pytest.fixture
def cleanup_storage_session(monkeypatch):
    class CleanupSession(_Session):
        async def scalar(self, _statement):
            return "cleanup-resource-token"

        async def execute(self, _statement):
            return SimpleNamespace(rowcount=1)

    session = CleanupSession()
    monkeypatch.setattr(creation_ownership, "get_async_session", lambda: _SessionContext(session))
    return session


@pytest.mark.parametrize("terminal_intent", ["cancelled", "failed"])
async def test_compensation_requires_input_cleanup_when_retention_is_disabled(
    monkeypatch, terminal_intent, cleanup_storage_session
) -> None:
    session = cleanup_storage_session
    operation = _operation(status="cleanup_pending", terminal_intent=terminal_intent)
    operation.settings = {}
    attempt = _attempt(status="cleanup_pending")
    attempt.lease_token = "lease-1"
    cleanup_result = SimpleNamespace(verified=True)

    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "release_retained_inputs", AsyncMock(side_effect=RuntimeError("pending")))
    complete_cleanup = AsyncMock(return_value={"status": "cleanup_pending"})
    monkeypatch.setattr(creation, "complete_cleanup", complete_cleanup)

    from framework.knowledge import kb_lifecycle

    monkeypatch.setattr(kb_lifecycle, "delete_kb_resources_by_identity", AsyncMock(return_value=cleanup_result))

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


async def test_compensation_is_decoupled_from_settings_constructibility(monkeypatch, cleanup_storage_session) -> None:
    """Cleanup must delete by row identity even when settings hold keys the KB constructor rejects."""
    session = cleanup_storage_session
    operation = _operation(status="cleanup_pending", terminal_intent="failed")
    # Full durable create-from-files settings shape, including the
    # enrichment flag and a key no constructor knows about yet.
    operation.settings = {
        "name": "Enterprise KB",
        "description": "",
        "source_type": "file",
        "tags_list": [],
        "group": "Knowledge Bases",
        "icon": None,
        "icon_color": None,
        "animation_type": None,
        "chunk_size": 1000,
        "overlap_percentage": 0.15,
        "chunking_strategy": "recursive",
        "vector_db_type": "pgvector",
        "kb_meta": None,
        "chunk_context_model": None,
        "enable_llm_enrichment": True,
        "enrichment_schema": None,
        "multi_vector_fields": None,
        "reranker_model": None,
        "default_title_alpha": None,
        "default_field_alphas_map": None,
        "is_public": True,
        "created_by_user_id": "user-1",
        "__future_setting__": 1,
    }
    attempt = _attempt(status="cleanup_pending")

    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(creation, "release_retained_inputs", AsyncMock())
    complete_cleanup = AsyncMock(return_value={"status": "failed_clean"})
    monkeypatch.setattr(creation, "complete_cleanup", complete_cleanup)

    from framework.knowledge import kb_lifecycle

    delete_by_identity = AsyncMock(return_value=SimpleNamespace(verified=True))
    monkeypatch.setattr(kb_lifecycle, "delete_kb_resources_by_identity", delete_by_identity)

    result = await creation.compensate_operation(str(operation.id), "tenant-1")

    assert result == {"status": "failed_clean"}
    delete_by_identity.assert_awaited_once_with(
        kb_id=str(operation.target_kb_id),
        kb_name="Enterprise KB",
        include_legacy_uploads=False,
    )
    complete_cleanup.assert_awaited_once_with(
        str(operation.id),
        "tenant-1",
        verified=True,
        error_category=None,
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
        "owner_protocol_version",
        "owner_intent",
        "owner_scope",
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
    assert payload["owner_protocol_version"] == 1
    assert payload["owner_intent"] == "product_global"
    assert payload["owner_scope"] == {
        "provider": "fabrikam",
        "scope_type": "product",
        "scope_id": "product-1",
    }

    operation.status = "failed_clean"
    operation.terminal_intent = "failed"
    operation.retention_expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    attempt.status = "failed_clean"
    attempt.stage = "failed_clean"
    assert creation.serialize_operation(operation, attempt)["allowed_actions"] == ["retry", "dismiss"]


def test_operation_envelope_rejects_incomplete_owner_scope() -> None:
    operation = _operation(status="processing")
    operation.owner_scope_id = None

    with pytest.raises(ValueError, match="owner scope is incomplete"):
        creation.serialize_operation(operation, _attempt(status="processing"))


def test_operation_envelope_preserves_fully_ownerless_legacy_shape() -> None:
    operation = _operation(status="processing")
    operation.owner_protocol_version = None
    operation.owner_provider = None
    operation.owner_scope_type = None
    operation.owner_scope_id = None

    payload = creation.serialize_operation(operation, _attempt(status="processing"))

    assert "owner_protocol_version" not in payload
    assert "owner_intent" not in payload
    assert "owner_scope" not in payload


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


class _NoneResult:
    def scalar_one_or_none(self) -> None:
        return None


class _CountResult:
    def scalar_one(self) -> int:
        return 0


class _OrderedFlushSession:
    """Session double recording the interleaving of adds and flushes."""

    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []
        self._results = iter([_NoneResult(), _CountResult()])

    def add(self, value: object) -> None:
        self.events.append(("add", value))

    def add_all(self, values: list[object]) -> None:
        for value in values:
            self.events.append(("add", value))

    async def flush(self) -> None:
        self.events.append(("flush", None))

    async def execute(self, _statement):
        return next(self._results)

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_begin_operation_flushes_attempt_before_staging_ledger_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ledger rows FK-reference the attempt with no ORM relationship between the
    mappers, so the unit of work will not order those inserts itself; without an
    explicit flush of the parents the commit dies on a ForeignKeyViolation."""
    session = _OrderedFlushSession()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)

    await creation.begin_operation(
        tenant_id="tenant-a",
        actor_id="user-a",
        idempotency_key="ordered-flush-1",
        name="ordered-flush-kb",
        source_type="files",
        settings={},
        manifests=[
            creation.ManifestInput(
                source_type="file",
                source_definition={"name": "a.md"},
                object_key="temp/kb/a.md",
                checksum_sha256=None,
                media_type="text/markdown",
                size_bytes=10,
            )
        ],
        runtime_context={},
    )

    attempt_add = next(
        i
        for i, (kind, value) in enumerate(session.events)
        if kind == "add" and isinstance(value, creation.KBCreationAttemptModel)
    )
    flushes = [i for i, (kind, _value) in enumerate(session.events) if kind == "flush"]
    ledger_adds = [
        i
        for i, (kind, value) in enumerate(session.events)
        if kind == "add" and isinstance(value, creation.KBCreationResourceLedgerModel)
    ]
    assert ledger_adds, "begin_operation must stage a ledger intent per uploaded object"
    assert any(attempt_add < f < min(ledger_adds) for f in flushes), (
        "the attempt must be flushed before any ledger row is added"
    )


@pytest.mark.asyncio
async def test_begin_operation_maps_an_active_name_conflict_raised_during_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    winner = SimpleNamespace(
        request_fingerprint="different-input",
    )

    class _FlushConflictSession:
        def __init__(self) -> None:
            self.results = iter(
                [
                    _ScalarOneOrNone(None),
                    _CountResult(),
                    _ScalarOneOrNone(None),
                    _ScalarOneOrNone(winner),
                ]
            )
            self.rolled_back = False
            self.statements: list[object] = []

        async def execute(self, statement):
            self.statements.append(statement)
            return next(self.results)

        def add_all(self, _values: list[object]) -> None:
            return None

        async def flush(self) -> None:
            raise creation.sa.exc.IntegrityError("INSERT", {}, Exception("duplicate active name"))

        async def rollback(self) -> None:
            self.rolled_back = True

    session = _FlushConflictSession()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)

    with pytest.raises(creation.CreationConflictError, match="active creation"):
        await creation.begin_operation(
            tenant_id="tenant-a",
            actor_id="user-a",
            idempotency_key="new-key",
            name="existing-kb",
            source_type="files",
            settings={},
            manifests=[_manifest("temp/op/sources/0000_notes.txt")],
            runtime_context={
                "knowledge_base_binding": {
                    "provider": "fabrikam",
                    "scope_type": "account",
                    "scope_id": "downtown",
                }
            },
        )

    assert session.rolled_back is True
    conflict_sql = str(session.statements[-1].whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert "owner_provider" in conflict_sql
    assert "owner_scope_type" in conflict_sql
    assert "owner_scope_id" in conflict_sql
    assert "downtown" in conflict_sql


class _ScalarOneOrNone:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _ReplaySession:
    """First submission sees no existing operation; the replay sees the winner."""

    def __init__(self) -> None:
        self.added: list[object] = []
        self.existing: object | None = None
        self.latest_attempt: object | None = None

    def add(self, value: object) -> None:
        self.added.append(value)
        if isinstance(value, creation.KBCreationAttemptModel):
            self.latest_attempt = value

    def add_all(self, values: list[object]) -> None:
        for value in values:
            self.add(value)
            if isinstance(value, creation.KBCreationOperationModel):
                self.existing = value

    async def flush(self) -> None:
        return None

    async def execute(self, statement):
        sql = str(statement)
        if "kb_creation_attempts" in sql:
            return SimpleNamespace(scalar_one_or_none=lambda: self.latest_attempt)
        if "count" in sql:
            return _CountResult()
        return _ScalarOneOrNone(self.existing)

    async def commit(self) -> None:
        return None


def _manifest(object_key: str) -> creation.ManifestInput:
    return creation.ManifestInput(
        source_type="file",
        source_definition={"filename": "notes.txt", "storage": "s3"},
        object_key=object_key,
        checksum_sha256="abc123",
        media_type="text/plain",
        size_bytes=42,
    )


@pytest.mark.asyncio
async def test_replay_with_identical_content_dedupes_despite_random_staging_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request fingerprint must cover content identity only. object_key embeds a
    per-request random staging segment, so fingerprinting it made every legitimate
    replay of an identical request 409 instead of returning the same operation."""
    session = _ReplaySession()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)

    common = {
        "tenant_id": "tenant-a",
        "actor_id": "user-a",
        "idempotency_key": "replay-key-1",
        "name": "replay-kb",
        "source_type": "files",
        "settings": {"chunk_size": None},
        "runtime_context": {},
    }
    first = await creation.begin_operation(manifests=[_manifest("temp/op/sources/0000-11111111_notes.txt")], **common)
    replay = await creation.begin_operation(manifests=[_manifest("temp/op/sources/0000-22222222_notes.txt")], **common)

    assert replay["id"] == first["id"]


@pytest.mark.asyncio
async def test_replay_rejects_a_different_scoped_binding_target(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ReplaySession()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    common = {
        "tenant_id": "tenant-a",
        "actor_id": "user-a",
        "idempotency_key": "scoped-replay-key",
        "name": "scoped-kb",
        "source_type": "files",
        "settings": {},
        "manifests": [_manifest("temp/op/sources/0000_notes.txt")],
    }

    await creation.begin_operation(
        runtime_context={"knowledge_base_binding": {"provider": "fabrikam", "scope_type": "hq", "scope_id": "hq-1"}},
        **common,
    )
    assert session.existing.owner_protocol_version == 1
    assert (session.existing.owner_provider, session.existing.owner_scope_type, session.existing.owner_scope_id) == (
        "fabrikam",
        "hq",
        "hq-1",
    )
    with pytest.raises(creation.CreationConflictError):
        await creation.begin_operation(
            runtime_context={
                "knowledge_base_binding": {
                    "provider": "fabrikam",
                    "scope_type": "account",
                    "scope_id": "location-1",
                }
            },
            **common,
        )


@pytest.mark.asyncio
async def test_begin_operation_rejects_an_incomplete_binding_target(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ReplaySession()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)

    with pytest.raises(ValueError, match="owner scope is incomplete"):
        await creation.begin_operation(
            tenant_id="tenant-a",
            actor_id="user-a",
            idempotency_key="malformed-binding-key",
            name="malformed-binding-kb",
            source_type="files",
            settings={},
            manifests=[_manifest("temp/op/sources/0000_notes.txt")],
            runtime_context={"knowledge_base_binding": {"provider": "fabrikam", "scope_type": "account"}},
        )


@pytest.mark.asyncio
async def test_publish_creates_scope_binding_in_the_publication_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = _operation(status="publishing")
    operation.runtime_context = {
        "knowledge_base_binding": {"provider": "fabrikam", "scope_type": "account", "scope_id": "location-1"}
    }
    attempt = _attempt(status="publishing")
    attempt.lease_token = "lease-1"
    attempt.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)

    class _PublishSession(_Session):
        committed = False

        async def execute(self, statement, _params=None):
            sql = str(statement)
            if "count(*)" in sql:
                return _ScalarResult(1)
            if sql.lstrip().startswith("UPDATE knowledge_bases"):
                return SimpleNamespace(rowcount=1)
            return SimpleNamespace()

        async def scalar(self, _statement):
            return "main-agent"

        async def commit(self) -> None:
            self.committed = True

    session = _PublishSession()
    binding_upsert = AsyncMock()
    monkeypatch.setattr(creation, "get_async_session", lambda: _SessionContext(session))
    monkeypatch.setattr(creation, "_load_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(creation, "_latest_attempt", AsyncMock(return_value=attempt))
    monkeypatch.setattr(
        "framework.services.scoped_resource_binding_service.upsert_scoped_resource_binding_in_session",
        binding_upsert,
    )

    await creation.publish_operation(operation.id, "tenant-a", "lease-1")

    binding_upsert.assert_awaited_once_with(
        session,
        provider="fabrikam",
        scope_type="account",
        scope_id="location-1",
        resource_type="knowledge_base",
        resource_id=str(operation.target_kb_id),
        binding_action="add",
    )
    assert session.committed is True
    assert operation.status == "ready"
