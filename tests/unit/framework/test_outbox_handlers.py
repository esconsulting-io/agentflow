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

from asyncpg.exceptions import (
    CheckViolationError,
    ForeignKeyViolationError,
    UniqueViolationError,
)
import pytest
from sqlalchemy.exc import IntegrityError

from framework.services.outbox_handlers import (
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    _absorb_integrity_error,
    _complete_execution_part,
    _legacy_usage_event_key,
    _record_agent_text_segment,
)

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


def test_legacy_usage_event_key_is_stable_for_same_payload() -> None:
    payload = {
        "tenant_name": "tenant-a",
        "principal_type": "human",
        "provider": "openai",
        "model_name": "openai/gpt-5.4-mini",
        "conversation_id": "conv_123",
        "call_id": "call_123",
        "input_tokens": 10,
        "output_tokens": 5,
        "total_cost_usd": 0.01,
        "success": True,
        "metadata": {"operation": "chat_completion"},
    }

    assert _legacy_usage_event_key(payload) == _legacy_usage_event_key(dict(payload))
