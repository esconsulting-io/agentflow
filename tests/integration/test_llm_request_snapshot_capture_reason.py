"""Capture-time history verdicts, recorded by real captures inside real root turns on real Postgres.

Each test names the production failure it detects:

- a call without a debug flag, or a delegated call, is not captured, or is captured under the wrong history scope;
- a JSON schema whose ``type`` is a list does not survive capture;
- a request that sends a window no root rebuild reproduces (turn-local context, a checkpointed history, a tool-loop
  iteration) runs a rebuild or records a verdict it cannot support;
- the first dispatch of an ordinary turn, or a prompt-prefix-only request, stops earning its verdict;
- a rebuild that outlives its budget stalls the capture instead of recording ``rebuild_error``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from agentflow_core import request_capture as snapshot_service
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.model_requests.message_seq import strip_seq_keys
from agentflow_core.request_capture import record_llm_request_snapshot
from agentflow_core.request_snapshots.llm_request_snapshot_service import get_request_snapshots_by_usage_event_keys
from tests.integration.api.canonical_usage_columns import truncate_exact_usage_events

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("processing_tenant")]

_SYSTEM = {"role": "system", "content": "You are a helper."}


@pytest.fixture(autouse=True)
async def _clean_tables(processing_tenant):
    db = await get_database()
    for phase in ("before", "after"):
        async with db.async_session_factory() as session:
            for statement in (
                "DELETE FROM llm_request_snapshots",
                "DELETE FROM llm_request_blobs",
                "DELETE FROM persistence_outbox",
                "DELETE FROM llm_parameter_receipts",
                "DELETE FROM llm_usage_events",
            ):
                await session.execute(sa.text(statement))
            await truncate_exact_usage_events(session)
            await session.commit()
        if phase == "before":
            yield


@pytest.fixture
def root_turn():
    """Open a root turn on a new conversation whose history holds one user message."""
    from agentflow_core.execution.recording import ExecutionService
    from agentflow_core.execution.root_turn import hold_root_turn
    from agentflow_core.execution.root_turn_authority import bind_root_turn
    from tests.fixtures.principals import canonical_test_user_id

    user_id = canonical_test_user_id("auth0|snapshot-capture-reason")

    @asynccontextmanager
    async def opened(call_id: str, *, parent_call_id: str | None = None):
        conversation = await ConversationService.create_conversation(owner_user_id=user_id, title="Capture reason")
        root = parent_call_id if parent_call_id is not None else call_id
        run = await ConversationService.create_run(
            conversation_id=conversation.id, root_call_id=root, user_id=user_id, message_id=None
        )
        await ConversationService.add_user_message_part(
            conversation_id=conversation.id, content="hi", seq=0, root_call_id=root
        )
        async with hold_root_turn(
            tenant_id=get_current_tenant(), conversation_id=conversation.id, run_id=run.id
        ) as lease:
            with bind_root_turn(lease):
                if parent_call_id is not None:
                    await ExecutionService.start_execution_part(
                        call_id=call_id,
                        conversation_id=conversation.id,
                        tool_name="DefaultSubAgent",
                        part_type="sub_agent_request",
                        input_data={"task": "Delegated task"},
                        parent_call_id=parent_call_id,
                        root_call_id=root,
                        seq=1,
                    )
                yield conversation.id
                await ConversationService.finalize_run(run.id, status="completed")

    return opened


@pytest.fixture
def rebuilds(monkeypatch) -> list[str]:
    """The conversations the capture rebuilt, each through the real rebuilder."""
    seen: list[str] = []
    real_rebuild = history_rebuilder.rebuild

    async def recording_rebuild(conversation_id, *args, **kwargs):
        seen.append(conversation_id)
        return await real_rebuild(conversation_id, *args, **kwargs)

    monkeypatch.setattr(history_rebuilder, "rebuild", recording_rebuild)
    return seen


async def _sent_history(conversation_id: str) -> list[dict]:
    """The history preparation sends for this conversation's next turn."""
    return strip_seq_keys(await history_rebuilder.rebuild(conversation_id))


async def _capture(
    key: str,
    *,
    messages: list[dict],
    conversation_id: str | None = None,
    parent_call_id: str | None = None,
    params: dict | None = None,
):
    context = SimpleNamespace(call_id=key, conversation_id=conversation_id, parent_call_id=parent_call_id)
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=context,
        usage_event_key=key,
        messages=messages,
        tools=None,
        params=params if params is not None else {"model": "m"},
    )
    db = await get_database()
    for _ in range(100):
        await asyncio.sleep(0.05)
        async with db.async_session_factory() as session:
            pending = (await session.execute(sa.text("SELECT count(*) FROM persistence_outbox"))).scalar_one()
        if pending == 0:
            return (await get_request_snapshots_by_usage_event_keys([key]))[key]
    raise AssertionError("outbox did not drain")


@pytest.mark.asyncio
async def test_first_dispatch_of_a_turn_is_captured_and_verified_against_the_real_rebuild(root_turn, rebuilds):
    async with root_turn("call_root") as conversation_id:
        history = await _sent_history(conversation_id)
        rebuilds.clear()
        snapshot = await _capture("call_root", messages=[_SYSTEM, *history], conversation_id=conversation_id)
    assert history and history[-1]["role"] == "user"
    assert rebuilds == [conversation_id]
    assert snapshot.history_scope == "conversation"
    assert snapshot.capture_reason == "verified"


@pytest.mark.asyncio
async def test_a_turn_that_sends_history_the_rebuild_does_not_reproduce_records_a_mismatch(root_turn):
    async with root_turn("call_drift") as conversation_id:
        history = await _sent_history(conversation_id)
        drifted = [*history[:-1], {**history[-1], "content": "not what the user wrote"}]
        snapshot = await _capture("call_drift", messages=[_SYSTEM, *drifted], conversation_id=conversation_id)
    assert snapshot.capture_reason == "mismatch"
    assert snapshot.fidelity == "mismatch_at_capture"


@pytest.mark.asyncio
async def test_params_whose_json_schema_types_are_lists_are_stored_intact():
    schema = {"type": "object", "properties": {"note": {"type": ["string", "null"]}}}
    params = {"model": "m", "response_format": {"type": "json_schema", "json_schema": {"schema": schema}}}
    snapshot = await _capture("call_schema", messages=[_SYSTEM], params=params)
    assert snapshot.params["response_format"]["json_schema"]["schema"] == schema


@pytest.mark.asyncio
async def test_delegated_call_records_its_scope_without_a_rebuild(root_turn, rebuilds):
    async with root_turn("call_child", parent_call_id="call_parent") as conversation_id:
        snapshot = await _capture(
            "call_child",
            messages=[{"role": "system", "content": "Child."}, {"role": "user", "content": "Delegated task."}],
            conversation_id=conversation_id,
            parent_call_id="call_parent",
        )
    assert rebuilds == []
    assert snapshot.history_scope == "delegated"
    assert snapshot.capture_reason == "delegated"
    assert "history_reconstruction" not in snapshot.params


@pytest.mark.asyncio
async def test_turn_local_context_after_the_user_message_records_mid_turn_without_a_rebuild(root_turn, rebuilds):
    async with root_turn("call_turn_local") as conversation_id:
        history = await _sent_history(conversation_id)
        rebuilds.clear()
        snapshot = await _capture(
            "call_turn_local",
            messages=[_SYSTEM, *history, {"role": "developer", "content": "Turn-local request context."}],
            conversation_id=conversation_id,
        )
    assert rebuilds == []
    assert snapshot.capture_reason == "mid_turn"
    assert snapshot.fidelity == "unknown"


@pytest.mark.asyncio
async def test_checkpointed_history_records_no_verdict_instead_of_a_false_mismatch(root_turn, rebuilds):
    """A checkpointed turn sends a summary plus a window, which a full rebuild can never reproduce."""
    async with root_turn("call_checkpointed") as conversation_id:
        snapshot = await _capture(
            "call_checkpointed",
            messages=[
                _SYSTEM,
                {"role": "user", "content": [{"type": "text", "text": "summary of earlier turns"}]},
                {"role": "user", "content": "hi"},
            ],
            conversation_id=conversation_id,
            params={"model": "m", "history_windowed": True},
        )
    assert rebuilds == []
    assert snapshot.capture_reason == "checkpointed"
    assert snapshot.fidelity == "unknown"


@pytest.mark.asyncio
async def test_tool_loop_iteration_reads_no_conversation_parts(root_turn, monkeypatch):
    """A mid-turn dispatch must not pay for a full parts scan whose verdict it cannot use."""
    part_reads: list[str] = []
    real_get_parts = ConversationService.get_conversation_parts

    async def counting_get_parts(conversation_id, *args, **kwargs):
        part_reads.append(conversation_id)
        return await real_get_parts(conversation_id, *args, **kwargs)

    async with root_turn("call_tool_loop") as conversation_id:
        history = await _sent_history(conversation_id)
        monkeypatch.setattr(ConversationService, "get_conversation_parts", staticmethod(counting_get_parts))
        snapshot = await _capture(
            "call_tool_loop",
            messages=[
                _SYSTEM,
                *history,
                {"role": "assistant", "content": None, "tool_calls": [{"id": "call_a", "type": "function"}]},
                {"role": "tool", "tool_call_id": "call_a", "content": "tool output"},
            ],
            conversation_id=conversation_id,
        )
    assert part_reads == []
    assert snapshot.capture_reason == "mid_turn"


@pytest.mark.asyncio
async def test_a_rebuild_past_its_budget_records_rebuild_error(root_turn, monkeypatch):
    monkeypatch.setattr(snapshot_service, "CAPTURE_REBUILD_TIMEOUT_S", 0)
    async with root_turn("call_timeout") as conversation_id:
        history = strip_seq_keys(await history_rebuilder.rebuild(conversation_id))
        snapshot = await _capture("call_timeout", messages=[_SYSTEM, *history], conversation_id=conversation_id)
    assert snapshot.capture_reason == "rebuild_error"
    assert snapshot.fidelity == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["system", "developer"])
async def test_prompt_prefix_only_request_verifies_against_empty_history(role):
    """A prefix-only request reconstructs against an empty history without reading anything."""
    snapshot = await _capture(f"call_prefix_{role}", messages=[{"role": role, "content": "Be helpful and concise."}])
    assert snapshot.capture_reason == "verified"
    assert snapshot.fidelity == "verified_at_capture"
