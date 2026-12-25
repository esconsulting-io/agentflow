"""Root history compaction keeps unconsumed child-notice receipts verbatim.

Only the provider SDK is substituted. Receipts, consumption, history rebuild,
compaction, checkpoints and Agent.run use their real paths.
"""

from __future__ import annotations

from html import unescape
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.conversation_memory import (
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    build_memory_checkpoint_fingerprint,
)
from agentflow_core.agents.memory_checkpoint import SummaryRequest
from agentflow_core.app.endpoints.chat_preparation import _rebuild_chat_history_for_request
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.batch import background_follow_up
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.child_notice_receipts import UNCONSUMED_RECEIPT_SEQS_KEY
from agentflow_core.database.connection import get_database
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.llm import model_dispatch
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.conftest import CompletionIntent, create_completed_sub_agent_source, provider_user_text
from tests.integration.test_background_completion_coalescing import queue_follow_up, start_foreground_run, unconsumed
from tests.integration.test_background_completion_follow_up_recovery import run_queued_jobs
from tests.integration.test_sub_agent_closed_progress import statements_for

pytestmark = [pytest.mark.integration, pytest.mark.database]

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
    """Seed pre-existing completed turns; receipt delivery below uses real run ownership."""
    with bound_scope_partition(state.partition):
        start = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=2 * turns)
        for turn in range(turns):
            call_id = f"foreground_{uuid4().hex}"
            for offset, kind, content in (
                (0, "user", f"Ordinary question {turn}"),
                (1, "agent_text", f"Answer {turn}: " + "alpha " * filler_tokens),
            ):
                await insert_historical_conversation_parts(
                    ConversationPartData(
                        id=f"{state.cid}_ordinary_{uuid4().hex}",
                        conversation_id=state.cid,
                        part_type=kind,
                        seq=start + 2 * turn + offset,
                        content=content,
                        call_id=call_id if kind == "agent_text" else None,
                        root_call_id=call_id,
                        status="completed" if kind == "agent_text" else None,
                        started_at=utc_now_aware(),
                        completed_at=utc_now_aware() if kind == "agent_text" else None,
                    )
                )


async def saved_receipt(state: CompletionIntent, *, body: str) -> ConversationPartData:
    """A receipt whose delivery turn never succeeded: saved, registered, unconsumed."""
    with bound_scope_partition(state.partition):
        seq = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=1)
        return await ConversationService.add_user_message_part(
            conversation_id=state.cid,
            content=body,
            seq=seq,
            part_id=f"msg_bg_receipt_{uuid4().hex}",
            root_call_id=f"agent_bg_follow_up_{uuid4().hex}",
            extra_metadata={"ui_hidden": True, "child_notice_receipt": True, "trigger_type": "background_sub_agent"},
        )


def summarizer(monkeypatch, mode: str) -> list[dict]:
    """Stand-in summarizer SDK: a timeout and an empty answer prevent complete summary coverage.

    These tests cover the written handoff, so the model compacts by summary, not natively.
    """
    calls: list[dict] = []
    monkeypatch.setattr(get_model_spec(SMALL_WINDOW_MODEL), "native_compaction", "none")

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

    monkeypatch.setattr(litellm_transport.litellm, "acompletion", completion)
    return calls


async def deliver(state: CompletionIntent, payload: dict) -> str:
    job_id = await queue_follow_up(state, payload)
    await run_queued_jobs(state)
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    return job_id


@pytest.mark.parametrize("summarizer_mode", ["timeout", "empty"])
async def test_summarizer_outage_keeps_receipts_pending_without_incomplete_dispatch(
    completion_intent, monkeypatch, summarizer_mode
):
    """A failed summary must leave receipts pending and send no incomplete context to the provider."""
    state = completion_intent
    await use_model(state.agent_id, SMALL_WINDOW_MODEL)
    summary_calls = summarizer(monkeypatch, summarizer_mode)
    older = await saved_receipt(state, body="Undelivered child result: supported finding 41.")
    await ordinary_turns(state, turns=2, filler_tokens=130_000)

    await deliver(state, state.payload)

    assert summary_calls, "the window must actually require compaction"
    assert state.provider_calls == []
    with bound_scope_partition(state.partition):
        newest = await ConversationService.get_conversation_part(
            background_follow_up.background_follow_up_seed_part_id(state.source_id)
        )
        checkpoint = await ConversationService.get_memory_checkpoint(state.cid)
    assert newest is not None
    assert await unconsumed(state) == frozenset({older.seq, newest.seq})
    assert checkpoint is None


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
                await manager.compact_history(
                    history,
                    request=SummaryRequest(model=SMALL_WINDOW_MODEL),
                    conversation_id=state.cid,
                    trigger_reason="test",
                )
    assert exceeded.value.message_tokens > exceeded.value.budget_tokens


async def rebuild_chat_history(state: CompletionIntent, *, keep_messages: int = 2) -> tuple[str, bool]:
    agent = SimpleNamespace(_db_agent_id=state.agent_id, config=SimpleNamespace(keep_messages=keep_messages))
    with bound_scope_partition(state.partition):
        conversation = await ConversationService.get_conversation(state.cid)
        history, _origin, windowed, _event = await _rebuild_chat_history_for_request(
            request=BaseAgentRequest(
                message="Next question", conversation_id=state.cid, message_id=f"msg_{uuid4().hex}"
            ),
            agent=agent,
            conversation=conversation,
            conversation_id=state.cid,
            is_new_conversation=False,
            current_user=get_auth_principal(),
        )
    return "\n".join(str(message.get("content")) for message in history), windowed


async def test_chat_checkpoint_window_never_hides_an_unconsumed_receipt(completion_intent):
    """Fails if a checkpoint window drops a receipt the model has not consumed, or stops windowing without one."""
    state = completion_intent
    fingerprint = build_memory_checkpoint_fingerprint(keep_messages=2, summary_model="openai/gpt-5.4").model_dump()
    await ordinary_turns(state, turns=2, filler_tokens=10)
    with bound_scope_partition(state.partition):
        covered = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=1)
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
        covered = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=1)
        conversation = await ConversationService.get_conversation(state.cid)
    assert UNCONSUMED_RECEIPT_SEQS_KEY not in conversation.metadata
    keep_messages = (await AgentFactory.create_from_db(state.agent_id)).config.keep_messages
    main_checkpoint = {
        "summary_text": "Main summary",
        "covered_until_seq": covered,
        "fingerprint": build_memory_checkpoint_fingerprint(
            keep_messages=keep_messages, summary_model="openai/gpt-5.4"
        ).model_dump(),
        "updated_at": "2026-10-25T00:00:00+00:00",
    }
    assert await ConversationService.compare_and_set_memory_checkpoint(state.cid, main_checkpoint, None) is True

    text, windowed = await rebuild_chat_history(state, keep_messages=keep_messages)
    assert windowed is True and "Ordinary question 0" not in text

    await deliver(state, state.payload)
    assert len(state.provider_calls) == 1
    hidden_input = provider_user_text(state.provider_calls[0])
    assert "Main summary" in hidden_input
    assert "Ordinary question 0" not in hidden_input
    assert await unconsumed(state) == frozenset()


@pytest.mark.parametrize("receipt_count", [1, 5], ids=["one-retrievable-result", "pinned-burst-over-budget"])
async def test_large_canonical_receipts_fit_the_model_or_fail_the_whole_prompt(completion_intent, receipt_count):
    """Real result receipts retain valid retrieval paths; a burst cannot evade the whole-prompt limit."""
    from agentflow_core.context.child_notice import CHILD_NOTICE_RESULT_KEY
    from agentflow_core.first_party.builtins.cached_result import get_cached_result
    from agentflow_core.tool_results.result_bounding import tool_result_budget_tokens
    from agentflow_core.tools.runtime_context import build_tool_runtime_context

    state = completion_intent
    model = SMALL_WINDOW_MODEL
    text = "PRIVATE-PEER-CACHE-RESULT:" + "你好世界🙂" * 100_000
    await start_foreground_run(state, "large_receipts")
    payloads = []
    for _ in range(receipt_count):
        payload = await create_completed_sub_agent_source(state, finding=text)
        payloads.append(payload)
        await deliver(state, payload)
    assert state.provider_calls == []
    await ordinary_turns(state, turns=2, filler_tokens=10)
    with bound_scope_partition(state.partition):
        history = await Agent._rebuild_llm_history_from_parts(state.cid, parent_call_id=None)
        manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=2))
        async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid) as lease:
            assert len(lease.unconsumed_receipt_seqs) == receipt_count
            with bind_root_turn(lease):
                if receipt_count > 1:
                    with pytest.raises(HistoryBudgetExceeded) as exceeded:
                        await manager.compact_history(
                            history,
                            request=SummaryRequest(model=model),
                            conversation_id=state.cid,
                            trigger_reason="test",
                        )
                    assert exceeded.value.message_tokens > exceeded.value.budget_tokens
                else:
                    # One fitted receipt needs no compaction: the request carries it as stored.
                    managed = history
                    with statements_for(await get_database()) as fit_reads:
                        fitted = await manager.fit_tool_messages_to_model(managed, model=model)
                    assert fit_reads == []
                    for message in fitted:
                        model_dispatch._strip_internal_message_keys(message)
                    assert all(CHILD_NOTICE_RESULT_KEY not in message for message in fitted)
                    wire = unescape(
                        next(
                            message["content"]
                            for message in fitted
                            if "<background_result" in message.get("content", "")
                        )
                    )
                    envelope, _ = json.JSONDecoder().raw_decode(
                        wire[wire.index("{", wire.index("<background_result")) :]
                    )
                    assert envelope["retrieval"]["cache_id"] == payloads[0]["tool_call_id"]
                    assert envelope["retrieval"]["source"] == "sub_agent_response"
                    assert envelope["budget_tokens"] == tool_result_budget_tokens(model)
                    assert any(cut["path"] == "finding" for cut in envelope["truncations"])
        assert len(await unconsumed(state)) == receipt_count
        if receipt_count == 1:
            runtime = build_tool_runtime_context(
                call_id=f"hydrate_{uuid4().hex}",
                conversation_id=state.cid,
                tenant_id=state.tenant,
                user_id=state.owner,
                agent_id=state.agent_id,
                parent_call_id="large_receipts_root",
                root_call_id="large_receipts_root",
                result_model=model,
                result_budget_tokens=tool_result_budget_tokens(model),
            )
            recovered = []
            start = 0
            while start is not None:
                page = await get_cached_result(
                    payloads[0]["tool_call_id"], path="finding", start_char=start, runtime=runtime
                )
                recovered.append(page["text"])
                following = page["next_start_char"]
                assert following is None or following > start
                start = following
            assert "".join(recovered) == text

            # The ID is a retrieval locator, not permission for a parallel child.
            # Exercise the actual registered tool with a genuine running sibling.
            from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
            from agentflow_core.models.executable import EventType
            from agentflow_core.tools.registry import tool_registry
            from tests.integration.test_root_child_question_continuation import running_child

            sibling_call, sibling_ownership, sibling_root = await running_child(state)
            sibling_job = sibling_ownership.job_id
            child_agent = await AgentDefinitionStore(await get_database()).get_agent_by_name(state.child_name)
            assert child_agent is not None
            sibling_runtime = build_tool_runtime_context(
                call_id=f"hydrate_sibling_{uuid4().hex}",
                parent_call_id=sibling_call,
                root_call_id=sibling_root,
                conversation_id=state.cid,
                tenant_id=state.tenant,
                user_id=state.owner,
                agent_id=child_agent.id,
                request_context=RuntimeContext(
                    memory_enabled=True,
                    agent_invocation_mode=AgentInvocationMode.DELEGATED,
                    background_task_id=sibling_job,
                    interactive_client=False,
                ),
                result_model=model,
                result_budget_tokens=tool_result_budget_tokens(model),
            )
            tool = tool_registry.get_tool("get_cached_result")
            assert tool is not None
            events = [
                event
                async for event in tool.run(
                    {"cache_id": payloads[0]["tool_call_id"], "path": "finding", "start_char": 0},
                    runtime=sibling_runtime,
                )
            ]
            assert "PRIVATE-PEER-CACHE-RESULT:" not in str([event.content for event in events])
            assert any(
                event.type == EventType.ERROR and event.content.get("error_type") == "CachedResultNotFound"
                for event in events
            )

            from dataclasses import replace

            grandchild = await create_completed_sub_agent_source(
                state,
                finding="AUTHORIZED-DIRECT-CHILD-RESULT",
                parent_call_id=sibling_call,
                root_call_id=sibling_root,
                agent_id=child_agent.id,
            )
            direct_runtime = replace(
                sibling_runtime, execution=replace(sibling_runtime.execution, call_id=f"hydrate_direct_{uuid4().hex}")
            )
            direct_events = [
                event
                async for event in tool.run(
                    {"cache_id": grandchild["tool_call_id"], "path": "finding", "start_char": 0}, runtime=direct_runtime
                )
            ]
            assert not [event for event in direct_events if event.type == EventType.ERROR]
            assert "AUTHORIZED-DIRECT-CHILD-RESULT" in str([event.content for event in direct_events])

            # The canonical post-execution cache must not turn the same private
            # child scope into an unrestricted cr_ alias.
            from agentflow_core.execution.recording import ExecutionService
            from agentflow_core.execution_contract import build_execution_part_id
            from agentflow_core.tools.result_summarizers import cache_large_result
            from agentflow_core.tools.runtime_context import tool_runtime_scope

            private_owner, private_ownership, private_root = await running_child(state)
            private_owner_job = private_ownership.job_id
            private_call = f"private_transcript_{uuid4().hex}"
            private_payload = {
                "videoId": "jNQXAC9IVRw",
                "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                "transcript": text,
                "total_chars": len(text),
                "language_code": "en",
                "is_generated": False,
                "truncated": False,
                "next_start_seconds": None,
                "duration_seconds": 60,
            }
            from agentflow_core.database.job_control.job_claim import job_claim_scope
            from agentflow_core.execution.root_turn_authority import detached_root_turn

            with job_claim_scope(private_ownership), detached_root_turn():
                seq = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=2)
                await ExecutionService.start_execution_part(
                    private_call,
                    state.cid,
                    "get_youtube_transcript",
                    "tool_request",
                    {"video_url_or_id": "jNQXAC9IVRw"},
                    parent_call_id=private_owner,
                    root_call_id=private_root,
                    seq=seq,
                )
                source_runtime = replace(
                    sibling_runtime,
                    execution=replace(
                        sibling_runtime.execution,
                        call_id=private_call,
                        root_call_id=private_root,
                        parent_call_id=private_owner,
                        background_task_id=private_owner_job,
                    ),
                )
                with tool_runtime_scope(source_runtime):
                    cached = await cache_large_result(
                        private_payload,
                        "get_youtube_transcript",
                        state.cid,
                        tool_call_id=private_call,
                        mode="threshold",
                    )
                assert cached is not None and cached["cache_id"].startswith("cr_")
                await ExecutionService.complete_execution_part(
                    build_execution_part_id(state.cid, private_call), output_data=private_payload, seq=seq + 1
                )
            owner_runtime = replace(
                source_runtime, execution=replace(source_runtime.execution, call_id=f"hydrate_owner_{uuid4().hex}")
            )
            owner_events = [
                event
                async for event in tool.run(
                    {"cache_id": cached["cache_id"], "path": "transcript", "start_char": 0}, runtime=owner_runtime
                )
            ]
            assert not [event for event in owner_events if event.type == EventType.ERROR]
            assert "PRIVATE-PEER-CACHE-RESULT:" in str([event.content for event in owner_events])
            alias_runtime = replace(
                sibling_runtime, execution=replace(sibling_runtime.execution, call_id=f"hydrate_alias_{uuid4().hex}")
            )
            alias_events = [
                event
                async for event in tool.run(
                    {"cache_id": cached["cache_id"], "path": "transcript", "start_char": 0}, runtime=alias_runtime
                )
            ]
            assert "PRIVATE-PEER-CACHE-RESULT:" not in str([event.content for event in alias_events])
            assert any(event.type == EventType.ERROR for event in alias_events)
