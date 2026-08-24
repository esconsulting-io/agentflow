"""Unit tests for the ``record_llm_usage`` enqueue conflict path.

The INSERT ... ON CONFLICT DO NOTHING lookup can race the outbox drain: the
conflicting row may be applied and deleted between the conflict and the
follow-up SELECT. The durable usage-event digest is the only authority for
deciding whether the losing enqueue is an identical retry or a conflict.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from framework.services import (
    outbox_handlers,  # noqa: F401 - registers HANDLER_RECORD_LLM_USAGE
    outbox_service,
)

pytestmark = pytest.mark.unit


class _FakeResult:
    def __init__(self, *, scalar: Any = None, mapping: dict[str, Any] | None = None) -> None:
        self._scalar = scalar
        self._mapping = mapping

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalar_one(self) -> Any:
        if self._scalar is None:
            raise AssertionError("scalar_one called on a conflict result")
        return self._scalar

    def mappings(self) -> _FakeResult:
        return self

    def one_or_none(self) -> dict[str, Any] | None:
        return self._mapping

    def one(self) -> dict[str, Any]:
        if self._mapping is None:
            raise AssertionError("one() would raise NoResultFound; use one_or_none()")
        return self._mapping


class _DrainedConflictSession:
    """INSERT conflicts, the outbox row is gone, and durable state is configurable."""

    def __init__(self, *, durable_digest: str | None = None) -> None:
        self.statements: list[str] = []
        self.durable_digest = durable_digest

    async def execute(self, stmt: object, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(stmt)
        self.statements.append(sql)
        if "INSERT INTO persistence_outbox" in sql:
            return _FakeResult(scalar=None)
        if "SELECT id, payload = CAST" in sql:
            return _FakeResult(mapping=None)
        if "SELECT usage_event_digest FROM llm_usage_events" in sql:
            mapping = {"usage_event_digest": self.durable_digest} if self.durable_digest is not None else None
            return _FakeResult(mapping=mapping)
        raise AssertionError(f"unexpected statement: {sql}")


def _usage_payload() -> dict[str, Any]:
    return {
        "usage_event_key": "evt-1",
        "tenant_name": "tenant-a",
        "user_id": "afp:v1:alice",
        "principal_type": "human",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "total_cost_usd": 0.25,
        "provider": "openai",
        "model_name": "openai/gpt-5.4",
        "pricing_version": "2026-08-15",
        "success": True,
    }


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("usage_event_key", " evt-1", "usage_event_key"),
        ("tenant_name", "tenant-a ", "tenant_name"),
        ("created_at", " 2026-07-10T12:00:00+00:00", "created_at"),
        ("user_id", " afp:v1:alice", "user_id"),
    ],
)
@pytest.mark.asyncio
async def test_enqueue_rejects_padded_typed_usage_fields(field: str, value: str, message: str) -> None:
    payload = _usage_payload()
    payload[field] = value

    with pytest.raises(ValueError, match=message):
        await outbox_service.enqueue_outbox_in_session(
            _DrainedConflictSession(), outbox_service._LLM_USAGE_HANDLER, payload
        )


@pytest.mark.asyncio
async def test_enqueue_conflict_row_drained_accepts_matching_durable_event() -> None:
    payload = _usage_payload()
    digest = outbox_service.LlmUsageOutboxPayload.decode(payload).usage_event_digest
    session = _DrainedConflictSession(durable_digest=digest)

    returned = await outbox_service.enqueue_outbox_in_session(session, outbox_service._LLM_USAGE_HANDLER, payload)

    assert isinstance(returned, str) and returned
    assert any("SELECT id, payload = CAST" in stmt for stmt in session.statements)
    assert any("SELECT usage_event_digest FROM llm_usage_events" in stmt for stmt in session.statements)


@pytest.mark.asyncio
async def test_enqueue_conflict_row_drained_rejects_different_durable_event() -> None:
    session = _DrainedConflictSession(durable_digest="0" * 64)

    with pytest.raises(ValueError, match="Conflicting record_llm_usage payload"):
        await outbox_service.enqueue_outbox_in_session(session, outbox_service._LLM_USAGE_HANDLER, _usage_payload())


@pytest.mark.asyncio
async def test_enqueue_conflict_row_drained_without_durable_event_is_indeterminate() -> None:
    session = _DrainedConflictSession()

    with pytest.raises(RuntimeError, match="indeterminate.*durable usage event is missing"):
        await outbox_service.enqueue_outbox_in_session(session, outbox_service._LLM_USAGE_HANDLER, _usage_payload())
