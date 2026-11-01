"""Unit tests for outbox handler error classification.

Verifies ``_absorb_integrity_error`` classifies by Postgres SQLSTATE code and
constraint name rather than asyncpg exception classes. This matters because
``postgresql+asyncpg`` double-wraps asyncpg errors: ``exc.orig`` is the
dialect wrapper (``AsyncAdapt_asyncpg_dbapi.IntegrityError``), and the raw
``asyncpg.exceptions.*`` exception sits at ``exc.orig.__cause__``. Earlier
revisions of this classifier used ``isinstance(exc.orig, UniqueViolationError)``
which silently returned False in production.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from asyncpg.exceptions import (
    CheckViolationError,
    ForeignKeyViolationError,
    UniqueViolationError,
)
import pytest
from sqlalchemy.exc import IntegrityError

from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from framework.services.outbox_handlers import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
    HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
    _absorb_integrity_error,
    _artifact_action_follow_up,
    _complete_execution_part,
    _goal_progress_after_artifact_action,
    _outbox_aware_datetime,
    _outbox_naive_datetime,
    _record_agent_text_segment,
    _record_llm_usage,
    _release_llm_budget_reservations,
    _trigger_background_follow_up,
    _validate_artifact_action_user,
    register_default_outbox_handlers,
)
from framework.services.outbox_service import get_registered_handlers

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


class _AsyncReturn:
    """Callable returning a fixed value from an awaitable — stand-in for the
    ``_conversation_exists`` DB probe so FK classification stays unit-pure."""

    def __init__(self, value: bool) -> None:
        self._value = value

    async def __call__(self, *args, **kwargs) -> bool:
        return self._value


class _DialectWrapper(Exception):
    """Stand-in for ``AsyncAdapt_asyncpg_dbapi.IntegrityError``.

    The real SQLAlchemy asyncpg dialect re-raises asyncpg exceptions
    through this layer; it copies ``pgcode`` / ``sqlstate`` off the
    asyncpg exception and chains the raw exception via ``__cause__``.
    """

    def __init__(self, cause: Exception, *, constraint_name: str | None = None) -> None:
        super().__init__(str(cause))
        self.__cause__ = cause
        self.pgcode = getattr(cause, "sqlstate", None)
        self.sqlstate = getattr(cause, "sqlstate", None)
        self.constraint_name = constraint_name


def _wrap_asyncpg(asyncpg_exc: Exception, *, constraint_name: str | None = None) -> IntegrityError:
    """Build a SQLAlchemy IntegrityError whose ``.orig`` is the dialect
    wrapper, matching what asyncpg-via-SQLAlchemy produces in production.
    """
    return IntegrityError(
        statement="INSERT ...",
        params=None,
        orig=_DialectWrapper(asyncpg_exc, constraint_name=constraint_name),
    )


def test_agent_segment_handler_names_keep_persisted_outbox_contract() -> None:
    assert HANDLER_RECORD_AGENT_TEXT_SEGMENT == "record_text_segment"
    assert HANDLER_RECORD_AGENT_REASONING_SEGMENT == "record_reasoning_segment"


def test_artifact_goal_handler_names_are_registered() -> None:
    from framework.artifacts.follow_up import (
        ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
    )

    assert HANDLER_ARTIFACT_ACTION_FOLLOW_UP == "artifact_action_follow_up"
    assert HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION == "goal_progress_after_artifact_action"
    assert HANDLER_ARTIFACT_ACTION_FOLLOW_UP == ARTIFACT_ACTION_FOLLOW_UP_OPERATION
    assert HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION == GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION

    register_default_outbox_handlers()
    registered = get_registered_handlers()

    assert HANDLER_ARTIFACT_ACTION_FOLLOW_UP in registered
    assert HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION in registered


@pytest.mark.asyncio
async def test_background_follow_up_handler_delegates_to_batch_processor(monkeypatch) -> None:
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr("framework.batch.processor._trigger_agent_background_follow_up", trigger_follow_up)

    assert HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP == "trigger_background_follow_up"
    monkeypatch.setattr("framework.services.outbox_service._handlers", {})
    register_default_outbox_handlers()
    handler = get_registered_handlers()["trigger_background_follow_up"]
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )
    await handler(
        {
            "job_id": "job_1",
            "conversation_id": "conv_1",
            "role": "tool",
            "tool_name": "search_web",
            "tool_call_id": "call_1",
            "success": True,
            "result": {"ok": True},
            "trigger_type": "background_tool",
            "trigger_display": "Background tool completed",
            "knowledge_base_scope": projection.to_payload(),
        }
    )

    trigger_follow_up.assert_awaited_once_with(
        job_id="job_1",
        conversation_id="conv_1",
        role="tool",
        tool_name="search_web",
        tool_call_id="call_1",
        success=True,
        result={"ok": True},
        trigger_type="background_tool",
        trigger_display="Background tool completed",
        knowledge_base_scope=projection,
    )


@pytest.mark.asyncio
async def test_budget_reservation_release_handler_propagates_retryable_failure(monkeypatch) -> None:
    release = AsyncMock(side_effect=RuntimeError("Redis lease missing"))
    monkeypatch.setattr("framework.services.outbox_handlers.release_budget_reservations", release)
    payload = {"usage_event_key": "usage-1", "reservations": [{"key": "budget", "reservation_id": "lease"}]}

    with pytest.raises(RuntimeError, match="Redis lease missing"):
        await _release_llm_budget_reservations(payload, session=object())

    release.assert_awaited_once_with(payload)


@pytest.mark.asyncio
async def test_budget_reservation_release_handler_completes_after_successful_replay(monkeypatch) -> None:
    release = AsyncMock()
    monkeypatch.setattr("framework.services.outbox_handlers.release_budget_reservations", release)
    payload = {"usage_event_key": "usage-1", "reservations": [{"key": "budget", "reservation_id": "lease"}]}

    await _release_llm_budget_reservations(payload, session=object())

    release.assert_awaited_once_with(payload)


@pytest.mark.asyncio
async def test_child_message_wake_handler_enqueues_long_running_wake_job(monkeypatch) -> None:
    enqueue_wake = AsyncMock(return_value="wake_job_1")
    process_async_job = AsyncMock()
    monkeypatch.setattr(
        "framework.services.child_message_wake_jobs.enqueue_child_message_wake_job",
        enqueue_wake,
    )
    monkeypatch.setattr("framework.batch.processor.process_async_job", process_async_job)
    monkeypatch.setattr("framework.services.outbox_handlers.get_current_tenant", lambda: "tenant-1")
    session = object()
    payload = {
        "user_id": "user_1",
        "job_id": "job_1",
        "conversation_id": "conv_1",
        "sub_agent_name": "ResearchAgent",
        "child_call_id": "call_1",
        "message": "Need a decision.",
        "wants_reply": True,
        "seq": 42,
        "knowledge_base_scope": KnowledgeBaseScopeProjection(
            authority=KnowledgeBaseScopeAuthority(
                selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
            )
        ).to_payload(),
    }
    projection = KnowledgeBaseScopeProjection.from_payload(payload["knowledge_base_scope"])

    monkeypatch.setattr("framework.services.outbox_service._handlers", {})
    register_default_outbox_handlers()
    handler = get_registered_handlers()["trigger_child_message_wake"]
    post_commit = await handler(payload, session=session)

    enqueue_wake.assert_awaited_once_with(
        session=session,
        tenant_id="tenant-1",
        user_id="user_1",
        child_job_id="job_1",
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="call_1",
        message="Need a decision.",
        wants_reply=True,
        seq=42,
        knowledge_base_scope=projection,
    )
    process_async_job.assert_not_awaited()

    # The description is ``fire_and_forget``'s failure-log grouping key, so it
    # names the operation only — interpolating the wake job id made every
    # dispatch its own label and identical failures never grouped.
    assert post_commit.description == "child_message_wake.dispatch"

    await post_commit.callback()

    process_async_job.assert_awaited_once_with(
        "wake_job_1",
        request_payload={
            "background_auth_mode": "internal_proxy",
            "operation": "child_message_wake",
            "conversation_id": "conv_1",
            "child_job_id": "job_1",
            "sub_agent_name": "ResearchAgent",
            "child_call_id": "call_1",
            "message": "Need a decision.",
            "wants_reply": True,
            "seq": 42,
            "knowledge_base_scope": projection.to_payload(),
        },
        tenant_id="tenant-1",
        user_id="user_1",
    )


@pytest.mark.asyncio
async def test_background_follow_up_handler_rejects_non_bool_success() -> None:
    with pytest.raises(ValueError, match="success"):
        await _trigger_background_follow_up(
            {
                "job_id": "job_1",
                "conversation_id": "conv_1",
                "role": "tool",
                "tool_name": "search_web",
                "tool_call_id": "call_1",
                "success": "true",
                "result": {"ok": True},
                "trigger_type": "background_tool",
                "trigger_display": "Background tool completed",
            }
        )


@pytest.mark.asyncio
async def test_artifact_action_follow_up_handler_rejects_missing_summary() -> None:
    with pytest.raises(ValueError, match="summary"):
        await _artifact_action_follow_up(
            {
                "conversation_id": "conv_1",
                "user_id": "auth0|user_1",
                "artifact_id": "art_1",
                "artifact_type": "draft_email",
                "label": "Email draft",
                "action_name": "email_sent",
                "event_id": "evt_1",
                "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
                "seed_part_id": "msg_art_art_1_email_sent_evt_1",
            }
        )


@pytest.mark.asyncio
async def test_artifact_action_follow_up_handler_enqueues_batch_job(monkeypatch) -> None:
    from framework.artifacts import follow_up

    enqueue_follow_up = AsyncMock()
    validate_action_user = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_artifact_action_follow_up_job", enqueue_follow_up)
    monkeypatch.setattr("framework.services.outbox_handlers._validate_artifact_action_user", validate_action_user)

    knowledge_base_scope = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )
    await _artifact_action_follow_up(
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "artifact_id": "art_1",
            "artifact_type": "draft_email",
            "label": "Email draft",
            "action_name": "email_sent",
            "event_id": "evt_1",
            "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
            "summary": {"recipient": "sam@example.com"},
            "seed_part_id": "msg_art_art_1_email_sent_evt_1",
            "knowledge_base_scope": knowledge_base_scope.to_payload(),
        }
    )

    validate_action_user.assert_awaited_once_with(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
    )
    enqueue_follow_up.assert_awaited_once_with(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_id="art_1",
        artifact_type="draft_email",
        label="Email draft",
        action_name="email_sent",
        event_id="evt_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        summary={"recipient": "sam@example.com"},
        seed_part_id="msg_art_art_1_email_sent_evt_1",
        knowledge_base_scope=knowledge_base_scope,
    )


@pytest.mark.asyncio
async def test_goal_progress_artifact_action_handler_enqueues_batch_job(monkeypatch) -> None:
    from framework.artifacts import follow_up

    enqueue_goal_progress = AsyncMock()
    validate_action_user = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_goal_progress_after_artifact_action_job", enqueue_goal_progress)
    monkeypatch.setattr("framework.services.outbox_handlers._validate_artifact_action_user", validate_action_user)

    knowledge_base_scope = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )
    await _goal_progress_after_artifact_action(
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
            "knowledge_base_scope": knowledge_base_scope.to_payload(),
        }
    )

    validate_action_user.assert_awaited_once_with(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
    )
    enqueue_goal_progress.assert_awaited_once_with(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        knowledge_base_scope=knowledge_base_scope,
    )


@pytest.mark.asyncio
async def test_goal_progress_artifact_action_handler_rejects_invalid_action_user(monkeypatch) -> None:
    from framework.artifacts import follow_up

    enqueue_goal_progress = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_goal_progress_after_artifact_action_job", enqueue_goal_progress)
    monkeypatch.setattr(
        "framework.services.outbox_handlers._validate_artifact_action_user",
        AsyncMock(side_effect=PermissionError("no access")),
    )

    with pytest.raises(PermissionError, match="no access"):
        await _goal_progress_after_artifact_action(
            {
                "conversation_id": "conv_1",
                "user_id": "auth0|user_2",
                "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
            }
        )

    enqueue_goal_progress.assert_not_awaited()


@pytest.mark.asyncio
async def test_artifact_action_follow_up_handler_rejects_user_without_conversation_access(monkeypatch) -> None:
    from framework.artifacts import follow_up

    enqueue_follow_up = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_artifact_action_follow_up_job", enqueue_follow_up)
    monkeypatch.setattr(
        "framework.services.outbox_handlers._validate_artifact_action_user",
        AsyncMock(side_effect=PermissionError("no access")),
    )

    with pytest.raises(PermissionError, match="no access"):
        await _artifact_action_follow_up(
            {
                "conversation_id": "conv_1",
                "user_id": "auth0|user_2",
                "artifact_id": "art_1",
                "artifact_type": "draft_email",
                "label": "Email draft",
                "action_name": "email_sent",
                "event_id": "evt_1",
                "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
                "summary": {"recipient": "sam@example.com"},
                "seed_part_id": "msg_art_art_1_email_sent_evt_1",
            }
        )

    enqueue_follow_up.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_artifact_action_user_accepts_accessible_artifact_action_part(monkeypatch) -> None:
    class _FakeDB:
        async def verify_conversation_access(
            self,
            conversation_id: str,
            user_id: str,
            *,
            required_access_level: str,
        ) -> bool:
            assert conversation_id == "conv_1"
            assert user_id == "auth0|user_1"
            assert required_access_level == ARTIFACT_WRITE_ACCESS_LEVEL
            return True

        async def get_conversation_part(self, part_id: str):
            assert part_id == "ctx_action_art_1_email_sent_evt_1"
            return SimpleNamespace(
                conversation_id="conv_1",
                part_type="system_event",
                extra_metadata={"trigger_type": "artifact_action"},
            )

    monkeypatch.setattr("framework.services.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))

    await _validate_artifact_action_user(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
    )


@pytest.mark.asyncio
async def test_validate_artifact_action_user_rejects_inaccessible_conversation(monkeypatch) -> None:
    class _FakeDB:
        async def verify_conversation_access(
            self,
            conversation_id: str,
            user_id: str,
            *,
            required_access_level: str,
        ) -> bool:
            assert conversation_id == "conv_1"
            assert user_id == "auth0|user_2"
            assert required_access_level == ARTIFACT_WRITE_ACCESS_LEVEL
            return False

        async def get_conversation_part(self, part_id: str):
            raise AssertionError(f"unexpected action-part lookup for inaccessible conversation: {part_id}")

    monkeypatch.setattr("framework.services.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))

    with pytest.raises(PermissionError, match="cannot access"):
        await _validate_artifact_action_user(
            conversation_id="conv_1",
            user_id="auth0|user_2",
            artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        )


@pytest.mark.asyncio
async def test_validate_artifact_action_user_rejects_action_part_from_other_conversation(monkeypatch) -> None:
    class _FakeDB:
        async def verify_conversation_access(
            self,
            conversation_id: str,
            user_id: str,
            *,
            required_access_level: str,
        ) -> bool:
            assert conversation_id == "conv_1"
            assert user_id == "auth0|user_1"
            assert required_access_level == ARTIFACT_WRITE_ACCESS_LEVEL
            return True

        async def get_conversation_part(self, part_id: str):
            return SimpleNamespace(
                conversation_id="conv_2",
                part_type="system_event",
                extra_metadata={"trigger_type": "artifact_action"},
            )

    monkeypatch.setattr("framework.services.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))

    with pytest.raises(ValueError, match="does not belong"):
        await _validate_artifact_action_user(
            conversation_id="conv_1",
            user_id="auth0|user_1",
            artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        )


@pytest.mark.asyncio
async def test_absorbs_unique_violation_through_dialect_wrapper() -> None:
    exc = _wrap_asyncpg(UniqueViolationError("duplicate key"), constraint_name="conversation_parts_pkey")
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", {"part_id": "seg_x"}) is True


@pytest.mark.asyncio
async def test_propagates_non_primary_key_unique_violation_for_retry() -> None:
    exc = _wrap_asyncpg(UniqueViolationError("duplicate seq"), constraint_name="idx_cp_conversation_seq")
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", {"part_id": "seg_x"}) is False


@pytest.mark.asyncio
async def test_absorbs_foreign_key_violation_only_when_conversation_absent(monkeypatch) -> None:
    monkeypatch.setattr(
        "framework.services.outbox_handlers._conversation_exists",
        _AsyncReturn(False),
    )
    exc = _wrap_asyncpg(ForeignKeyViolationError("conversation_id fk"))
    payload = {"conversation_id": "conv_gone", "part_id": "seg_y"}
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", payload) is True


@pytest.mark.asyncio
async def test_retries_foreign_key_violation_when_conversation_still_exists(monkeypatch) -> None:
    """An FK error while the conversation row is present must NOT discard the
    write — a different FK or a transient gap would otherwise lose a real row."""
    monkeypatch.setattr(
        "framework.services.outbox_handlers._conversation_exists",
        _AsyncReturn(True),
    )
    exc = _wrap_asyncpg(ForeignKeyViolationError("some other fk"))
    payload = {"conversation_id": "conv_present", "part_id": "seg_y"}
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", payload) is False


@pytest.mark.asyncio
async def test_absorbs_when_sqlstate_lives_on_raw_driver_error_without_dialect_wrapper() -> None:
    """Defence against a future driver swap that drops the dialect layer."""

    class _UniqueViolation:
        sqlstate = "23505"
        constraint_name = "conversation_parts_pkey"

    raw = _UniqueViolation()
    exc = IntegrityError(statement="INSERT ...", params=None, orig=raw)
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", {"part_id": "seg_z"}) is True


@pytest.mark.asyncio
async def test_complete_execution_part_handler_lets_database_reserve_seq(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def _complete(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "framework.services.outbox_handlers.ExecutionService.complete_execution_part",
        _complete,
    )

    await _complete_execution_part(
        {
            "part_id": "call_1",
            "output_data": {"ok": True},
            "status": "completed",
            "seq": 123,
        }
    )

    assert captured["part_id"] == "call_1"
    assert "seq" not in captured


@pytest.mark.asyncio
async def test_text_segment_handler_forwards_streaming_status_for_durable_begin(monkeypatch) -> None:
    """The durable streaming begin enqueues through the text-segment handler,
    so the handler must forward ``status`` and the streaming metadata it
    carries — otherwise the recovered row would not read as a partial stream."""
    captured: dict[str, object] = {}

    async def _record(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "framework.services.outbox_handlers.ExecutionService.record_agent_text_segment",
        _record,
    )

    await _record_agent_text_segment(
        {
            "conversation_id": "conv_1",
            "call_id": "call_1",
            "content": "partial answer",
            "seq": 7,
            "part_id": "seg_stream_text_7",
            "status": "streaming",
            "extra_metadata": {"content_type": "text", "stream_state": "streaming", "partial": True},
        }
    )

    assert captured["status"] == "streaming"
    assert captured["part_id"] == "seg_stream_text_7"
    assert captured["extra_metadata"]["stream_state"] == "streaming"
    assert captured["extra_metadata"]["partial"] is True


@pytest.mark.asyncio
async def test_propagates_other_integrity_errors_for_retry() -> None:
    exc = _wrap_asyncpg(CheckViolationError("check constraint"))
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", {}) is False


@pytest.mark.asyncio
async def test_propagates_when_orig_is_none() -> None:
    """A SQLAlchemy IntegrityError with no underlying driver exception
    (e.g. ORM-layer constraint check) is propagated so the worker retries.
    """
    exc = IntegrityError(statement="INSERT ...", params=None, orig=None)  # type: ignore[arg-type]
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", {}) is False


@pytest.mark.asyncio
async def test_propagates_when_pgcode_is_unknown() -> None:
    """A valid DB exception with a SQLSTATE we don't classify propagates."""

    class _UnknownDbError(Exception):
        pgcode = "42P01"  # undefined_table — unrelated to idempotency/FK

    exc = IntegrityError(statement="INSERT ...", params=None, orig=_UnknownDbError())
    assert await _absorb_integrity_error(exc, "record_agent_text_segment", {}) is False


def test_outbox_aware_datetime_returns_aware_utc_for_timestamptz_columns() -> None:
    """``timestamptz`` columns must receive an aware UTC datetime — asyncpg
    encodes a naive bind using the client's local timezone and stores the wrong
    instant on any non-UTC host."""
    from datetime import datetime, timedelta, timezone

    aware = _outbox_aware_datetime("2026-07-07T13:00:00+00:00", "created_at")
    assert aware == datetime(2026, 7, 7, 13, 0, 0, tzinfo=timezone.utc)
    assert aware.tzinfo is not None
    assert aware.utcoffset() == timedelta(0)

    # A non-UTC offset is normalized to the same UTC instant, still aware.
    shifted = _outbox_aware_datetime("2026-07-07T09:00:00-04:00", "created_at")
    assert shifted == datetime(2026, 7, 7, 13, 0, 0, tzinfo=timezone.utc)
    assert shifted.tzinfo is not None

    # A naive ISO string is treated as UTC and returned aware.
    naive_input = _outbox_aware_datetime("2026-07-07T13:00:00", "created_at")
    assert naive_input == datetime(2026, 7, 7, 13, 0, 0, tzinfo=timezone.utc)
    assert naive_input.tzinfo is not None

    assert _outbox_aware_datetime(None, "created_at") is None


def test_outbox_naive_datetime_keeps_naive_utc_for_wall_clock_columns() -> None:
    """``conversation_parts.started_at``/``completed_at`` are naive UTC by
    design — the helper normalizes to naive UTC and never attaches tzinfo."""
    from datetime import datetime

    naive = _outbox_naive_datetime("2026-07-07T09:00:00-04:00", "started_at")
    assert naive == datetime(2026, 7, 7, 13, 0, 0)
    assert naive.tzinfo is None

    already_naive = _outbox_naive_datetime("2026-07-07T13:00:00", "started_at")
    assert already_naive == datetime(2026, 7, 7, 13, 0, 0)
    assert already_naive.tzinfo is None

    assert _outbox_naive_datetime(None, "started_at") is None


@pytest.mark.asyncio
async def test_record_llm_usage_binds_aware_created_at(monkeypatch) -> None:
    """The ``llm_usage_events.created_at`` bind must be aware UTC so asyncpg
    stores the true instant. A naive bind lands +local-offset in the future on
    a non-UTC host — the bug this fix closes."""
    from datetime import datetime, timedelta, timezone

    captured: dict[str, object] = {}
    monkeypatch.setattr("framework.services.outbox_handlers.get_current_tenant", lambda: "tenant")
    monkeypatch.setattr("framework.billing.rejected_admission_usage.get_current_tenant", lambda: "tenant")

    class _InsertedRow:
        """Stands in for the RETURNING row of a successful insert."""

        @staticmethod
        def scalar_one_or_none():
            return "evt-1"

    class _NoAttempt:
        def mappings(self):
            return self

        def one_or_none(self):
            return None

    class _CapturingSession:
        async def scalar(self, _statement, _params):
            # No retained rejection: this fixture exercises the ledger writer.
            return {"eligible_attempt_id": None, "attempt_found": False}

        async def execute(self, _statement, params):
            if "FROM provider_attempt_evidence" in str(_statement):
                return _NoAttempt()
            captured.update(params)
            # The writer reads the RETURNING row to tell an insert from an
            # ON CONFLICT no-op; reporting the insert keeps this test on the
            # single statement whose binds it exists to check.
            return _InsertedRow()

    created_at_iso = "2026-07-07T13:00:00+00:00"
    await _record_llm_usage(
        {
            "usage_event_key": "evt-1",
            "tenant_name": "tenant",
            "principal_type": "human",
            "provider": "anthropic",
            "model_name": "claude",
            "pricing_version": "v1",
            "success": False,
            "accounting_contract_version": 1,
            "created_at": created_at_iso,
        },
        session=_CapturingSession(),
    )

    bound = captured["created_at"]
    assert bound.tzinfo is not None
    assert bound.utcoffset() == timedelta(0)
    assert bound == datetime(2026, 7, 7, 13, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_complete_execution_part_handler_forwards_the_executor_stamped_completion(monkeypatch) -> None:
    """A tool's ``completed_at`` is when the tool finished, not when this worker applied the row.

    The write is outboxed, so the gap between the two is queue lag. Letting
    ``complete_execution_part`` stamp its own ``utc_now_naive()`` folded that lag
    into the row's ``duration_ms``, making the one number a reader would trust
    for "how long did this tool take" wrong by however backed up the outbox was.
    """
    captured: dict[str, object] = {}

    async def _complete(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "framework.services.outbox_handlers.ExecutionService.complete_execution_part",
        _complete,
    )

    await _complete_execution_part(
        {
            "part_id": "call_1",
            "output_data": {"ok": True},
            "status": "completed",
            "completed_at": "2026-08-08T12:00:00+00:00",
        }
    )

    assert captured["completed_at"] == datetime(2026, 8, 8, 12, 0, 0)


@pytest.mark.asyncio
async def test_complete_execution_part_handler_tolerates_a_payload_without_a_completion_time(monkeypatch) -> None:
    """Rows already sitting in the outbox from before this field existed still apply."""
    captured: dict[str, object] = {}

    async def _complete(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "framework.services.outbox_handlers.ExecutionService.complete_execution_part",
        _complete,
    )

    await _complete_execution_part({"part_id": "call_1", "status": "completed"})

    assert captured["completed_at"] is None
