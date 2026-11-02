"""Root history compaction keeps unconsumed child-notice receipts verbatim.

Only the provider SDK is substituted. Receipts, consumption, history rebuild,
compaction, checkpoints and Agent.run use their real paths.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.endpoints.chat_preparation import _rebuild_chat_history_for_request
from app.endpoints.shared import BaseAgentRequest
from framework.agents.agent import Agent
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
    build_memory_checkpoint_fingerprint,
)
from framework.batch import background_follow_up
from framework.context.tool_context import get_auth_principal
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.execution.runtime_partition import bound_scope_partition
from framework.llm import litellm_service
from framework.services.child_notice_receipts import UNCONSUMED_RECEIPT_SEQS_KEY
from framework.services.conversation_root_turn_service import bind_root_turn
from framework.services.conversation_service import ConversationService
from framework.utils.conversation_serializer import hold_root_turn
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.conftest import CompletionIntent, create_completed_sub_agent_source, provider_user_text
from tests.integration.test_background_completion_coalescing import queue_follow_up, unconsumed
from tests.integration.test_background_completion_follow_up_recovery import run_queued_jobs

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]

SMALL_WINDOW_MODEL = "openai/gpt-5.4-mini"
SUMMARY_TEXT = "Earlier turns discussed the quarterly filler material."


async def use_model(agent_id: str, model: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE agents SET llm_config = CAST(:config AS jsonb) WHERE id = :id"),
            {"config": f'{{"model": "{model}"}}', "id": agent_id},
        )
        await session.commit()


async def ordinary_turns(state: CompletionIntent, *, turns: int, filler_tokens: int) -> None:
    """Persist completed foreground user/answer pairs whose answers fill the window."""
    db = await get_database()
    with bound_scope_partition(state.partition):
        start = await ConversationService.reserve_conversation_part_seq_block(state.cid, block_size=2 * turns)
        for turn in range(turns):
            call_id = f"foreground_{uuid4().hex}"
            for offset, kind, content in (
                (0, "user", f"Ordinary question {turn}"),
                (1, "agent_text", f"Answer {turn}: " + "alpha " * filler_tokens),
            ):
                await db.create_conversation_part(
                    ConversationPartData(
                        id=f"{state.cid}_ordinary_{uuid4().hex}",
                        conversation_id=state.cid,
                        part_type=kind,
                        seq=start + 2 * turn + offset,
                        content=content,
                        call_id=call_id if kind == "agent_text" else None,
                        root_call_id=call_id,
                        status="completed" if kind == "agent_text" else None,
                        started_at=utc_now_naive(),
                        completed_at=utc_now_naive() if kind == "agent_text" else None,
                    )
                )


async def saved_receipt(state: CompletionIntent, *, body: str) -> ConversationPartData:
    """A receipt whose delivery turn never succeeded: saved, registered, unconsumed."""
    with bound_scope_partition(state.partition):
        seq = await ConversationService.reserve_conversation_part_seq_block(state.cid, block_size=1)
        return await ConversationService.add_user_message_part(
            conversation_id=state.cid,
            content=body,
            seq=seq,
            part_id=f"msg_bg_receipt_{uuid4().hex}",
            root_call_id=f"agent_bg_follow_up_{uuid4().hex}",
            extra_metadata={"ui_hidden": True, "child_notice_receipt": True, "trigger_type": "background_sub_agent"},
        )


def summarizer(monkeypatch, mode: str) -> list[dict]:
    """Stand-in summarizer SDK: a timeout and an empty answer are the outages memory already degrades from."""
    calls: list[dict] = []

    async def completion(**kwargs):
        calls.append(kwargs)
        if mode == "timeout":
            raise TimeoutError("summarizer provider timed out")
        return SimpleNamespace(
            id=f"chatcmpl_summary_{uuid4().hex}",
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=SUMMARY_TEXT if mode == "summary" else ""), finish_reason="stop"
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    monkeypatch.setattr(litellm_service._litellm_any, "acompletion", completion)
    return calls


async def deliver(state: CompletionIntent, payload: dict) -> str:
    job_id = await queue_follow_up(state, payload)
    await run_queued_jobs(state)
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    return job_id


@pytest.mark.parametrize("summarizer_mode", ["timeout", "empty"])
async def test_unconsumed_receipt_outside_recent_window_reaches_model_without_summarizer(
    completion_intent, monkeypatch, summarizer_mode
):
    """Fails if a summarizer outage fails the turn or drops an undelivered receipt."""
    state = completion_intent
    await use_model(state.agent_id, SMALL_WINDOW_MODEL)
    summary_calls = summarizer(monkeypatch, summarizer_mode)
    older = await saved_receipt(state, body="Undelivered child result: supported finding 41.")
    await ordinary_turns(state, turns=2, filler_tokens=130_000)

    await deliver(state, state.payload)

    assert summary_calls, "the window must actually require compaction"
    assert len(state.provider_calls) == 1
    wire = provider_user_text(state.provider_calls[0])
    assert older.content in wire
    assert "Ordinary question 0" not in wire
    assert await unconsumed(state) == frozenset()


async def test_consumed_receipt_compacts_like_ordinary_history(completion_intent, monkeypatch):
    """Fails if a consumed receipt stays pinned."""
    state = completion_intent
    await use_model(state.agent_id, SMALL_WINDOW_MODEL)
    summary_calls = summarizer(monkeypatch, "summary")
    await deliver(state, state.payload)
    with bound_scope_partition(state.partition):
        consumed = await ConversationService.get_conversation_part(
            background_follow_up.background_follow_up_seed_part_id(state.source_id)
        )
    assert await unconsumed(state) == frozenset()
    await ordinary_turns(state, turns=2, filler_tokens=130_000)
    assert summary_calls == []

    await deliver(state, await create_completed_sub_agent_source(state, finding=23))

    assert summary_calls
    wire = provider_user_text(state.provider_calls[-1])
    assert SUMMARY_TEXT in wire
    assert consumed.content not in wire


async def test_pinned_receipts_over_budget_raise_history_budget_exceeded(completion_intent):
    """Fails if receipts that cannot fit are silently dropped instead of failing explicitly."""
    state = completion_intent
    for _ in range(3):
        await saved_receipt(state, body="Owned completion: " + "beta " * 100_000)
    await ordinary_turns(state, turns=2, filler_tokens=10)
    with bound_scope_partition(state.partition):
        history = await Agent._rebuild_llm_history_from_parts(state.cid, parent_call_id=None)
        manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=2))
        async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid) as lease:
            assert len(lease.unconsumed_receipt_seqs) == 3
            with bind_root_turn(lease), pytest.raises(HistoryBudgetExceeded) as exceeded:
                await manager.manage_conversation_history(
                    history, conversation_id=state.cid, active_model=SMALL_WINDOW_MODEL
                )
    assert exceeded.value.message_tokens > exceeded.value.budget_tokens


async def rebuild_chat_history(state: CompletionIntent) -> tuple[str, bool]:
    agent = SimpleNamespace(_db_agent_id=state.agent_id, config=SimpleNamespace(keep_messages=2))
    with bound_scope_partition(state.partition):
        conversation = await ConversationService.get_conversation(state.cid)
        history, _state, _origin, windowed, _event = await _rebuild_chat_history_for_request(
            request=BaseAgentRequest(
                message="Next question", conversation_id=state.cid, message_id=f"msg_{uuid4().hex}"
            ),
            agent=agent,
            conversation=conversation,
            conversation_id=state.cid,
            is_new_conversation=False,
            origin_type="user_chat",
            current_user=get_auth_principal(),
        )
    return "\n".join(str(message.get("content")) for message in history), windowed


async def test_chat_checkpoint_window_never_hides_an_unconsumed_receipt(completion_intent):
    """Fails if a checkpoint window drops a receipt the model has not consumed, or stops windowing without one."""
    state = completion_intent
    fingerprint = build_memory_checkpoint_fingerprint(keep_messages=2).model_dump()
    await ordinary_turns(state, turns=2, filler_tokens=10)
    with bound_scope_partition(state.partition):
        covered = await ConversationService.reserve_conversation_part_seq_block(state.cid, block_size=1)
    checkpoint = {
        "summary_text": "Checkpoint summary",
        "covered_until_seq": covered,
        "fingerprint": fingerprint,
        "updated_at": "2026-10-25T00:00:00+00:00",
    }
    assert await ConversationService.compare_and_set_memory_checkpoint(state.cid, checkpoint, None) is True
    text, windowed = await rebuild_chat_history(state)
    assert windowed is True
    assert "Ordinary question 0" not in text

    receipt = await saved_receipt(state, body="Undelivered child result: supported finding 41.")
    newer = {**checkpoint, "covered_until_seq": receipt.seq, "updated_at": "2026-10-25T00:00:01+00:00"}
    assert await ConversationService.compare_and_set_memory_checkpoint(state.cid, newer, checkpoint["updated_at"])
    text, windowed = await rebuild_chat_history(state)
    assert windowed is False
    assert receipt.content in text


async def test_conversation_persisted_on_main_replays_and_windows(completion_intent):
    """Fails if a conversation without receipt state, with a checkpoint written by main, stops serving turns."""
    state = completion_intent
    await ordinary_turns(state, turns=3, filler_tokens=10)
    with bound_scope_partition(state.partition):
        covered = await ConversationService.reserve_conversation_part_seq_block(state.cid, block_size=1)
        conversation = await ConversationService.get_conversation(state.cid)
    assert UNCONSUMED_RECEIPT_SEQS_KEY not in conversation.metadata
    main_checkpoint = {
        "summary_text": "Main summary",
        "covered_until_seq": covered,
        "fingerprint": build_memory_checkpoint_fingerprint(keep_messages=2).model_dump(),
        "updated_at": "2026-10-25T00:00:00+00:00",
    }
    assert await ConversationService.compare_and_set_memory_checkpoint(state.cid, main_checkpoint, None) is True

    text, windowed = await rebuild_chat_history(state)
    assert windowed is True and "Ordinary question 0" not in text

    await deliver(state, state.payload)
    assert len(state.provider_calls) == 1
    assert await unconsumed(state) == frozenset()
