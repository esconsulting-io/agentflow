"""End-to-end pin for the mid-stream-failure persistence contract.

Mid-stream LLM failures (provider drop, timeout, tool-error marker) used to
emit an SSE error event but lose the partial buffer entirely — the user
reloaded and saw a generic "Something went wrong" placeholder via the
``Executable.run`` exception handler instead of the tokens they had just
seen on screen.

The fix lives across two layers:

- ``Agent._process_chat_turn`` checkpoints a durable ``conversation_parts``
  row at every visible delta via
  ``ExecutionService.begin_assistant_message_state`` /
  ``checkpoint_assistant_message_state``. On mid-stream failure the row is
  flipped to ``stream_state='failed_partial'`` carrying the actual
  exception's ``error_type`` / ``error_message``.
- ``Executable.run``'s ``except Exception`` block reads
  ``_has_durable_assistant_message_state(context)`` (which checks
  ``context.assistant_message_state_part_id`` plus a non-completed state)
  and skips the generic-placeholder write when the inner generator
  already preserved the partial. A single failure produces a single
  ``conversation_parts`` row carrying the actual partial content.

This file pins the four user-visible properties of that contract end-to-
end against a real Postgres tenant pair so a regression in either layer
gets caught at the contract level the user actually cares about:

1. The ``Event.error`` SSE frame carries the original ``error_type`` /
   ``error_message`` (not coerced to "Something went wrong").
2. ``conversation_parts`` ends up with exactly one assistant text row
   carrying the partial assistant text.
3. That row's ``extra_metadata`` carries ``is_error=True`` plus matching
   ``error_type`` / ``error_message`` (the keys the timeline projector
   uses to render a failure marker).
4. Tenant B's view of ``conversation_parts`` for the same conversation_id
   is empty, with a positive control on tenant A asserting the row did
   land before the cross-tenant probe runs.

Failure-injection seam: a minimal ``Agent`` subclass overrides ``chat()``
to yield three text deltas and then raise ``_ProviderStreamError``. The
production ``_process_chat_turn`` consumer is the exact code under test —
it accumulates the deltas into ``content_buffer`` and the inner
checkpointing path persists the row — so this exercises the real
persistence path without monkey-patching litellm internals.

Lives under tests/security/ rather than tests/component/streaming/ because
the cross-tenant prong needs the existing ``isolated_tenants`` session
fixture (which provisions disposable tenant pairs and forces NullPool to
survive the function-vs-session event-loop boundary the ASGI middleware
imposes), and keeping all four assertions in a single file keeps the
contract lock-step rather than scattered across the streaming and
isolation suites.

Skipped when ``DATABASE_URL`` isn't configured (see ``conftest.py``).
"""

from __future__ import annotations

import hashlib
import os
from typing import Any
import uuid

import pytest
import sqlalchemy as sa

from framework.agents.agent import Agent
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.database.connection import get_database, set_current_tenant
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from framework.utils.async_tasks import drain_background_tasks

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


# ---------------------------------------------------------------------------
# Failure-injection agent: subclass Agent, override chat() to yield N text
# deltas then raise. ``_process_chat_turn`` is the production code under
# test — it accumulates the deltas into ``content_buffer`` and checkpoints
# the durable row at each delta, so the failure path exercises the same
# persistence path a real provider drop would.
# ---------------------------------------------------------------------------

_PARTIAL_CHUNKS = ("Hello, ", "I am partially ", "streamed when")
_PARTIAL_CONTENT = "".join(_PARTIAL_CHUNKS)
_FAILURE_TYPE = "ProviderStreamError"
_FAILURE_MESSAGE = "upstream provider dropped the connection"


class _ProviderStreamError(RuntimeError):
    """Distinct exception class so ``error_type`` is unambiguous in assertions."""


_ProviderStreamError.__name__ = _FAILURE_TYPE  # match the constant the assertions check


class _FailingMidStreamAgent(Agent):
    """Yields three text deltas, then raises mid-stream.

    Mirrors the LiteLLM consumer contract that ``_process_chat_turn``
    reads (``Event.delta`` carrying ``str`` content). Re-raises after
    yielding so the inner checkpoint+re-raise path in production code
    fires the ``failed_partial`` checkpoint with the accumulated buffer.
    """

    def __init__(self):
        super().__init__(
            name="StreamingFailureTestAgent",
            enable_planning=False,
            enable_reflection=False,
            max_turns=1,
        )

    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        for chunk in _PARTIAL_CHUNKS:
            yield (
                Event.delta(
                    call_id=context.call_id,
                    content=chunk,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                ),
                None,
            )
        raise _ProviderStreamError(_FAILURE_MESSAGE)


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _stub_llm_service():
    """Register a placeholder LLM service so ``Agent.llm_service`` doesn't try
    to auto-initialise a real LiteLLM client during construction.

    The failure-injection agent overrides ``chat()`` directly so the
    registered service is never invoked — the placeholder just has to be
    present (the property at ``Agent.llm_service`` raises if neither the
    constructor arg nor the registry has one).
    """
    ServiceRegistry.clear()

    class _NullLLMService:
        pass

    ServiceRegistry.register("llm_service", _NullLLMService())
    yield
    ServiceRegistry.clear()


async def _seed_conversation(tenant: str, *, conversation_id: str, user_id: str) -> None:
    """Insert a conversation row in the given tenant — required for the FK
    on the partial ``conversation_parts`` row the failure path will write.
    """
    grant_id = "cg_" + hashlib.md5(f"{conversation_id}:owner:{user_id}".encode()).hexdigest()
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO conversations (id, owner_user_id, title, is_active) "
                    "VALUES (:id, :user_id, :title, true)"
                ),
                {
                    "id": conversation_id,
                    "user_id": user_id,
                    "title": f"streaming-failure-{tenant}",
                },
            )
            await session.execute(
                sa.text(
                    """
                    INSERT INTO conversation_grants (
                        id, conversation_id, grantee_type, grantee_id,
                        access_level, grant_source, granted_by_user_id
                    )
                    VALUES (:grant_id, :conversation_id, 'user', :user_id, 'owner', 'owner', :user_id)
                    """
                ),
                {"grant_id": grant_id, "conversation_id": conversation_id, "user_id": user_id},
            )
            await session.commit()
    finally:
        set_current_tenant(None)


async def _fetch_agent_parts(tenant: str, conversation_id: str) -> list[dict[str, Any]]:
    """Return every assistant text row under the given conversation
    in *tenant*'s database. Each row is a dict so callers can assert on
    content + extra_metadata + status.
    """
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    "SELECT id, content, status, extra_metadata "
                    "FROM conversation_parts "
                    "WHERE conversation_id = :conversation_id AND part_type = :part_type "
                    "ORDER BY seq ASC"
                ),
                {"conversation_id": conversation_id, "part_type": AGENT_TEXT_PART_TYPE},
            )
            return [dict(row) for row in result.mappings().all()]
    finally:
        set_current_tenant(None)


async def _drive_failing_chat(tenant: str, *, conversation_id: str) -> list[Event]:
    """Run the failing agent under tenant *tenant* and return the SSE events.

    Drains background tasks before returning so any fire_and_forget work
    has settled by the time the caller reads ``conversation_parts``.
    """
    set_current_tenant(tenant)
    try:
        agent = _FailingMidStreamAgent()
        events: list[Event] = []
        async for event in agent.run(
            input="trigger a mid-stream failure",
            stream=True,
            verbose=True,
            call_id=f"call_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            conversation_history=[],
        ):
            events.append(event)
        await drain_background_tasks(timeout=5.0)
        return events
    finally:
        set_current_tenant(None)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestStreamingFailurePersistence:
    """Pin the four user-visible properties of the mid-stream-failure fix."""

    async def test_sse_error_event_carries_original_error(self, isolated_tenants: tuple[str, str]):
        """Assertion #1: the ``Event.error`` SSE frame must surface the
        original ``error_type`` / ``error_message`` (not the generic
        "Something went wrong" placeholder)."""
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        events = await _drive_failing_chat(tenant_a, conversation_id=conv_id)

        error_events = [e for e in events if e.type == EventType.ERROR]
        assert len(error_events) == 1, (
            f"Expected exactly one error event from a single mid-stream failure; got {len(error_events)}. "
            f"Full event types: {[e.type.value for e in events]}"
        )
        error = error_events[0]
        assert isinstance(error.content, dict), f"Error event content must be a dict, got {type(error.content)!r}"
        assert error.content.get("error_type") == _FAILURE_TYPE, (
            f"Error event lost the original error_type. Got {error.content.get('error_type')!r}, "
            f"expected {_FAILURE_TYPE!r}. Full content: {error.content!r}"
        )
        assert error.content.get("error_message") == _FAILURE_MESSAGE, (
            f"Error event lost the original error_message. Got {error.content.get('error_message')!r}, "
            f"expected {_FAILURE_MESSAGE!r}."
        )

    async def test_partial_segment_persisted_with_streamed_content(self, isolated_tenants: tuple[str, str]):
        """Assertion #2: ``conversation_parts`` must contain a partial
        assistant text segment carrying the tokens streamed before the
        failure (not lost, not replaced by the generic placeholder)."""
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        await _drive_failing_chat(tenant_a, conversation_id=conv_id)

        agent_parts = await _fetch_agent_parts(tenant_a, conv_id)
        # Contract: ONE row, not two. Without the outer-layer guard
        # (``_has_durable_assistant_message_state`` in Executable.run),
        # we'd get a second row from the placeholder write — the
        # incremental checkpoints landed by ``_process_chat_turn``
        # already cover the partial.
        assert len(agent_parts) == 1, (
            f"Expected exactly one agent conversation_part row after a single mid-stream failure; "
            f"got {len(agent_parts)}. Rows: {agent_parts!r}. "
            f"Two rows means the Executable.run placeholder write fired alongside the durable checkpoint — "
            f"the _has_durable_assistant_message_state guard regressed."
        )
        part = agent_parts[0]
        assert part["content"] == _PARTIAL_CONTENT, (
            f"Persisted partial content lost the streamed tokens. Got {part['content']!r}, "
            f"expected {_PARTIAL_CONTENT!r} (concatenation of the deltas yielded before the raise)."
        )
        # Generic placeholder text must not appear — its presence would
        # mean the outer-layer guard didn't run and we fell through to the
        # legacy "Something went wrong" write.
        assert "Something went wrong" not in (part["content"] or ""), (
            f"Persisted row contains the generic placeholder, not the streamed partial. Row: {part!r}"
        )
        # The durable row's terminal status reflects the failure transition
        # that ``checkpoint_assistant_message_state`` writes on the inner
        # ``except Exception`` branch.
        assert part["status"] == "failed_partial", (
            f"Persisted row's status doesn't reflect the failure transition. "
            f"Got {part['status']!r}, expected 'failed_partial'. Row: {part!r}"
        )

    async def test_partial_segment_carries_error_metadata(self, isolated_tenants: tuple[str, str]):
        """Assertion #3: the partial segment's ``extra_metadata`` must
        carry ``is_error=True`` plus the actual exception's type and
        message — that's what the timeline projector keys on to render
        the row as a failure rather than a normal assistant turn (see
        ``test_timeline_marks_rehydrated_root_error_assistant_message``).
        """
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        await _drive_failing_chat(tenant_a, conversation_id=conv_id)

        agent_parts = await _fetch_agent_parts(tenant_a, conv_id)
        assert len(agent_parts) == 1
        metadata = agent_parts[0]["extra_metadata"]
        assert isinstance(metadata, dict), (
            f"extra_metadata on the partial row must be a JSON object. Got {type(metadata)!r}: {metadata!r}"
        )
        assert metadata.get("is_error") is True, (
            f"Partial row missing is_error=True flag — timeline projector won't render this as a failure. "
            f"Full extra_metadata: {metadata!r}"
        )
        assert metadata.get("error_type") == _FAILURE_TYPE, (
            f"Partial row's error_type doesn't match the raised exception class. "
            f"Got {metadata.get('error_type')!r}, expected {_FAILURE_TYPE!r}. Full: {metadata!r}"
        )
        assert metadata.get("error_message") == _FAILURE_MESSAGE, (
            f"Partial row's error_message doesn't match the raised exception message. "
            f"Got {metadata.get('error_message')!r}, expected {_FAILURE_MESSAGE!r}."
        )

    async def test_partial_does_not_leak_into_other_tenant(self, isolated_tenants: tuple[str, str]):
        """Assertion #4: tenant B's view of ``conversation_parts`` must
        NOT contain tenant A's partial.

        Lives in this file (rather than ``test_tenant_isolation.py``)
        because the partial row is created by an in-process code path
        that touches the tenant-scoped DB engine cache — a surface where
        a tenant-scope bug would manifest. Asserting isolation alongside
        the persistence properties keeps the contract lock-step.
        """
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        await _drive_failing_chat(tenant_a, conversation_id=conv_id)

        # Sanity check: the partial DID land in tenant A — so a zero
        # count in tenant B is genuinely "didn't leak", not "didn't run".
        tenant_a_parts = await _fetch_agent_parts(tenant_a, conv_id)
        assert len(tenant_a_parts) == 1, (
            f"Pre-condition failed: partial did not land in tenant A. Got {tenant_a_parts!r}. "
            f"Cross-tenant assertion is meaningless without the positive control."
        )

        tenant_b_parts = await _fetch_agent_parts(tenant_b, conv_id)
        assert tenant_b_parts == [], (
            f"Tenant B's conversation_parts contains rows for conversation_id {conv_id!r}, "
            f"which exists only in tenant A. The persistence path crossed the tenant boundary. "
            f"Rows seen in tenant B: {tenant_b_parts!r}"
        )
