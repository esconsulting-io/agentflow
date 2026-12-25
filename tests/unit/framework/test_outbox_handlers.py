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

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from asyncpg.exceptions import (
    CheckViolationError,
    ForeignKeyViolationError,
    UniqueViolationError,
)
import pytest
from sqlalchemy.exc import IntegrityError

from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from agentflow_core.database.outbox_contract import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
    HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
)
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution_contract import HANDLER_RECORD_AGENT_REASONING_SEGMENT, HANDLER_RECORD_AGENT_TEXT_SEGMENT
from agentflow_core.outbox_service import get_registered_handlers
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from agentflow_core.workers.outbox_handlers import (
    _absorb_integrity_error,
    _artifact_action_follow_up,
    _complete_execution_part,
    _goal_progress_after_artifact_action,
    _outbox_aware_datetime,
    _record_agent_text_segment,
    _record_llm_usage,
    _validate_artifact_action_user,
    register_default_outbox_handlers,
)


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


# Stands in for the outbox transaction the worker passes to each handler.
_SESSION = object()


def _artifact_action_database(monkeypatch: pytest.MonkeyPatch, *, has_access: bool) -> list[dict[str, object]]:
    """Serve the handlers' action-user check from a database where the user has *has_access*; return its checks."""
    access_checks: list[dict[str, object]] = []

    class _FakeDB:
        async def verify_conversation_access(
            self, conversation_id: str, user_id: str, *, required_access_level: str, session: object
        ) -> bool:
            access_checks.append(
                {
                    "conversation_id": conversation_id,
                    "user_id": user_id,
                    "required_access_level": required_access_level,
                    "session": session,
                }
            )
            return has_access

        async def get_conversation_part(self, part_id: str, *, session: object):
            assert part_id == "ctx_action_art_1_email_sent_evt_1"
            assert session is _SESSION
            return SimpleNamespace(
                conversation_id="conv_1",
                part_type="system_event",
                extra_metadata={"trigger_type": "artifact_action"},
            )

    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationPartReadStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))
    return access_checks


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
    from agentflow_core.artifacts.follow_up import (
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
            },
            session=_SESSION,
        )


@pytest.mark.asyncio
async def test_artifact_action_follow_up_handler_enqueues_batch_job(monkeypatch) -> None:
    from agentflow_core.batch import artifact_follow_up as follow_up
    from agentflow_core.budget.providers import tenant_budget_context

    enqueue_follow_up = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_artifact_action_follow_up_job", enqueue_follow_up)
    access_checks = _artifact_action_database(monkeypatch, has_access=True)

    knowledge_base_scope = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )
    budget_context = tenant_budget_context("tenant")
    scope_snapshot = RuntimeScopeSnapshot(
        runtime_provider="bridge",
        runtime_scope_path=({"provider": "bridge", "scopeType": "account", "scopeId": "account-a"},),
        runtime_effective_config={},
        runtime_context={},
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
            "model_policy_overlay": None,
            "budget_context": budget_context.model_dump(mode="json", by_alias=True),
            "runtime_scope_snapshot": scope_snapshot.to_payload(),
        },
        session=_SESSION,
    )

    assert access_checks == [
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "required_access_level": ARTIFACT_WRITE_ACCESS_LEVEL,
            "session": _SESSION,
        }
    ]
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
        model_policy_overlay=None,
        budget_context=budget_context,
        runtime_scope_snapshot=scope_snapshot,
        session=_SESSION,
    )


@pytest.mark.asyncio
async def test_goal_progress_artifact_action_handler_enqueues_batch_job(monkeypatch) -> None:
    from agentflow_core.batch import artifact_follow_up as follow_up
    from agentflow_core.budget.providers import tenant_budget_context

    enqueue_goal_progress = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_goal_progress_after_artifact_action_job", enqueue_goal_progress)
    access_checks = _artifact_action_database(monkeypatch, has_access=True)

    knowledge_base_scope = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )
    budget_context = tenant_budget_context("tenant")
    scope_snapshot = RuntimeScopeSnapshot(
        runtime_provider="bridge",
        runtime_scope_path=({"provider": "bridge", "scopeType": "account", "scopeId": "account-a"},),
        runtime_effective_config={},
        runtime_context={},
    )

    await _goal_progress_after_artifact_action(
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
            "knowledge_base_scope": knowledge_base_scope.to_payload(),
            "model_policy_overlay": None,
            "budget_context": budget_context.model_dump(mode="json", by_alias=True),
            "runtime_scope_snapshot": scope_snapshot.to_payload(),
        },
        session=_SESSION,
    )

    assert access_checks == [
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "required_access_level": ARTIFACT_WRITE_ACCESS_LEVEL,
            "session": _SESSION,
        }
    ]
    enqueue_goal_progress.assert_awaited_once_with(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        knowledge_base_scope=knowledge_base_scope,
        model_policy_overlay=None,
        budget_context=budget_context,
        runtime_scope_snapshot=scope_snapshot,
        session=_SESSION,
    )


@pytest.mark.asyncio
async def test_goal_progress_artifact_action_handler_rejects_invalid_action_user(monkeypatch) -> None:
    from agentflow_core.batch import artifact_follow_up as follow_up

    enqueue_goal_progress = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_goal_progress_after_artifact_action_job", enqueue_goal_progress)
    _artifact_action_database(monkeypatch, has_access=False)

    with pytest.raises(PermissionError, match="cannot access the conversation"):
        await _goal_progress_after_artifact_action(
            {
                "conversation_id": "conv_1",
                "user_id": "auth0|user_2",
                "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
            },
            session=_SESSION,
        )

    enqueue_goal_progress.assert_not_awaited()


@pytest.mark.asyncio
async def test_artifact_action_follow_up_handler_rejects_user_without_conversation_access(monkeypatch) -> None:
    from agentflow_core.batch import artifact_follow_up as follow_up

    enqueue_follow_up = AsyncMock()
    monkeypatch.setattr(follow_up, "enqueue_artifact_action_follow_up_job", enqueue_follow_up)
    _artifact_action_database(monkeypatch, has_access=False)

    with pytest.raises(PermissionError, match="cannot access the conversation"):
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
            },
            session=_SESSION,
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
            session: object,
        ) -> bool:
            assert session is _SESSION
            assert conversation_id == "conv_1"
            assert user_id == "auth0|user_1"
            assert required_access_level == ARTIFACT_WRITE_ACCESS_LEVEL
            return True

        async def get_conversation_part(self, part_id: str, *, session: object):
            assert part_id == "ctx_action_art_1_email_sent_evt_1"
            return SimpleNamespace(
                conversation_id="conv_1",
                part_type="system_event",
                extra_metadata={"trigger_type": "artifact_action"},
            )

    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationPartReadStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))

    await _validate_artifact_action_user(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        session=_SESSION,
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
            session: object,
        ) -> bool:
            assert session is _SESSION
            assert conversation_id == "conv_1"
            assert user_id == "auth0|user_2"
            assert required_access_level == ARTIFACT_WRITE_ACCESS_LEVEL
            return False

        async def get_conversation_part(self, part_id: str, *, session: object):
            raise AssertionError(f"unexpected action-part lookup for inaccessible conversation: {part_id}")

    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationPartReadStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))

    with pytest.raises(PermissionError, match="cannot access"):
        await _validate_artifact_action_user(
            conversation_id="conv_1",
            user_id="auth0|user_2",
            artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
            session=_SESSION,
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
            session: object,
        ) -> bool:
            assert session is _SESSION
            assert conversation_id == "conv_1"
            assert user_id == "auth0|user_1"
            assert required_access_level == ARTIFACT_WRITE_ACCESS_LEVEL
            return True

        async def get_conversation_part(self, part_id: str, *, session: object):
            return SimpleNamespace(
                conversation_id="conv_2",
                part_type="system_event",
                extra_metadata={"trigger_type": "artifact_action"},
            )

    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.ConversationPartReadStore", lambda owner: owner)
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.get_database", AsyncMock(return_value=_FakeDB()))

    with pytest.raises(ValueError, match="does not belong"):
        await _validate_artifact_action_user(
            conversation_id="conv_1",
            user_id="auth0|user_1",
            artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
            session=_SESSION,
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
        "agentflow_core.workers.outbox_handlers.conversation_exists",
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
        "agentflow_core.workers.outbox_handlers.conversation_exists",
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
        "agentflow_core.workers.outbox_handlers.ExecutionService.complete_execution_part",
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
        "agentflow_core.workers.outbox_handlers.ExecutionService.record_agent_text_segment",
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


def test_outbox_part_timestamps_are_aware_utc() -> None:
    """``conversation_parts.started_at``/``completed_at`` are timestamptz: an offset is
    converted to UTC, and a naive string from a payload queued before the change is read as UTC."""
    offset = _outbox_aware_datetime("2026-07-07T09:00:00-04:00", "started_at")
    assert offset == datetime(2026, 7, 7, 13, 0, 0, tzinfo=timezone.utc)

    queued_naive = _outbox_aware_datetime("2026-07-07T13:00:00", "started_at")
    assert queued_naive == datetime(2026, 7, 7, 13, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_record_llm_usage_binds_aware_created_at(monkeypatch) -> None:
    """The ``llm_usage_events.created_at`` bind must be aware UTC so asyncpg
    stores the true instant. A naive bind lands +local-offset in the future on
    a non-UTC host — the bug this fix closes."""
    from datetime import datetime, timedelta, timezone

    captured: dict[str, object] = {}
    monkeypatch.setattr("agentflow_core.workers.outbox_handlers.get_current_tenant", lambda: "tenant")

    class _InsertedRow:
        """Stands in for the RETURNING row of a successful insert."""

        @staticmethod
        def scalar_one_or_none():
            return "evt-1"

    class _CapturingSession:
        async def execute(self, _statement, params):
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
        "agentflow_core.workers.outbox_handlers.ExecutionService.complete_execution_part",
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

    assert captured["completed_at"] == datetime(2026, 8, 8, 12, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_complete_execution_part_handler_tolerates_a_payload_without_a_completion_time(monkeypatch) -> None:
    """Rows already sitting in the outbox from before this field existed still apply."""
    captured: dict[str, object] = {}

    async def _complete(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "agentflow_core.workers.outbox_handlers.ExecutionService.complete_execution_part",
        _complete,
    )

    await _complete_execution_part({"part_id": "call_1", "status": "completed"})

    assert captured["completed_at"] is None


@pytest.mark.asyncio
async def test_a_failed_wake_still_dispatches_the_descendant_cancellation(monkeypatch) -> None:
    """Fails when the two post-commit steps of a failed sub-agent depend on each other, or when its wake is missing."""
    handlers = "agentflow_core.workers.outbox_handlers"
    completed = SimpleNamespace(conversation_id="conv_1")
    wake = AsyncMock(side_effect=ConnectionError("wake is unavailable"))
    dispatch = AsyncMock()
    monkeypatch.setattr(f"{handlers}.ExecutionService.complete_execution_part", AsyncMock(return_value=completed))
    monkeypatch.setattr(
        f"{handlers}.enqueue_subtree_cancellation_job_in_session", AsyncMock(return_value=("job_1", {"id": "job_1"}))
    )
    monkeypatch.setattr(f"{handlers}.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(f"{handlers}.notify_conversation_streams_changed", wake)
    monkeypatch.setattr(f"{handlers}.agent_jobs.process_async_job", dispatch)

    post_commit = await _complete_execution_part(
        {
            "part_id": "call_1",
            "status": "failed",
            "descendant_cancellation": {"user_id": "user_1", "conversation_id": "conv_1", "parent_call_id": "call_1"},
        },
        session=_SESSION,
    )

    assert post_commit is not None
    wake.assert_not_awaited()
    dispatch.assert_not_awaited()
    await post_commit.callback()
    wake.assert_awaited_once_with(["conv_1"])
    dispatch.assert_awaited_once()
