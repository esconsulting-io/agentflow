"""Real root lifecycle proof for source-bound, atomic compaction checkpoints."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.conversation_memory import ConversationMemoryManager, build_memory_checkpoint_fingerprint
from agentflow_core.agents.hydration_retention import replay_tool_result_evictions
from agentflow_core.agents.memory_checkpoint import MemoryCheckpoint, SummaryRequest
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.system_context import conversation_summary_event
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.conversations.history_rebuilder import rebuild
from agentflow_core.database import conversation_part_queries
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import Agent, Conversation, ConversationPart
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.models.system_events import SystemEventKind, build_system_event
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


class _ControlledSummarizer:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.prompts: list[str] = []

    async def create_chat_completion(self, **_kwargs):
        self.prompts.append(_kwargs["messages"][0]["content"])
        self.started.set()
        await self.finish.wait()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="controlled summary"))])


async def _checkpoint_and_events(conversation_id: str) -> tuple[dict | None, list[dict]]:
    async with get_async_session() as session:
        checkpoint = await session.scalar(
            sa.text("SELECT extra_metadata->'llm_memory_checkpoint' FROM conversations WHERE id=:id"),
            {"id": conversation_id},
        )
        rows = (
            (
                await session.execute(
                    sa.text("""
                    SELECT id, extra_metadata, parent_call_id, root_call_id, replaced_at
                    FROM conversation_parts
                    WHERE conversation_id=:id AND id LIKE 'ctx_compaction%'
                    ORDER BY id
                """),
                    {"id": conversation_id},
                )
            )
            .mappings()
            .all()
        )
    return checkpoint, [dict(row) for row in rows]


async def test_compaction_waits_for_verified_source_and_commits_events_atomically(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Own-tail updates/window refresh succeed; changed prefix/head and partial event writes cannot commit."""
    tasks: list[asyncio.Task] = []
    summarizers: list[_ControlledSummarizer] = []
    conversation_ids: list[str] = []
    agent_id = f"checkpoint_agent_{uuid4().hex}"
    principal = set_full_context_fixture(None, processing_tenant, "checkpoint-owner", agent_id=agent_id)
    database = await get_database()

    async def run_case(case: str) -> tuple[str, str, dict | None, list[dict], dict | None]:
        # A "legacy_" case seeds the exact row the conversation-summary-v2 writer
        # stored: no references or recent user messages, another model and policy.
        mode = case.removeprefix("legacy_")
        previous = (
            {
                "summary_text": "prior summary",
                "covered_until_seq": 1,
                "summarized_images": [],
                "fingerprint": {
                    "summary_model": "openai/gpt-5.4-mini",
                    "prompt_version": "conversation-summary-v2",
                    "retention_policy": "keep_messages:5",
                },
                "updated_at": "2026-11-01T00:00:00+00:00",
            }
            if case.startswith("legacy_")
            else MemoryCheckpoint(
                summary_text="prior summary",
                covered_until_seq=1,
                fingerprint=build_memory_checkpoint_fingerprint(
                    keep_messages=1, summary_model="openrouter/openai/gpt-5.4"
                ),
            ).model_dump()
            if mode in {"window", "markers"}
            else None
        )
        conversation = await ConversationService.create_conversation(
            owner_user_id=principal.user_id,
            agent_id=agent_id,
            title="checkpoint lifecycle",
            metadata={"llm_memory_checkpoint": previous} if previous else {},
        )
        conversation_id = conversation.id
        conversation_ids.append(conversation_id)
        covered_seq = 2 if previous else 1
        covered_id = f"covered_{uuid4().hex}"
        visible_id = f"ctx_compaction_visible_{conversation_id}_root_{covered_seq}"
        marker = build_system_event(
            kind=SystemEventKind.HISTORY_COMPACTION_VISIBLE,
            trigger_display="Compacted earlier messages",
            body="Earlier history was summarized.",
            metadata={"covered_until_seq": 1, "compacted_count": 1},
        )
        # Only pre-existing business history is seeded. Runs, leases, and new assistant writes are real owners below.
        async with get_async_session() as session, session.begin():
            history = [
                ConversationPart(
                    id=covered_id,
                    conversation_id=conversation_id,
                    part_type="system_event" if mode == "markers" else "user",
                    seq=covered_seq,
                    content=marker.content if mode == "markers" else "covered source",
                    extra_metadata=marker.extra_metadata if mode == "markers" else {},
                ),
                ConversationPart(
                    id=f"tail_{uuid4().hex}",
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=covered_seq + 1,
                    content="retained tail",
                    extra_metadata={},
                ),
            ]
            if previous:
                history.append(
                    ConversationPart(
                        id=f"prior_{uuid4().hex}",
                        conversation_id=conversation_id,
                        part_type="user",
                        seq=1,
                        content="already summarized",
                        extra_metadata={},
                    )
                )
            if mode != "atomic":
                history.append(
                    ConversationPart(
                        id=visible_id,
                        conversation_id=conversation_id,
                        part_type="system_event",
                        seq=covered_seq + 2,
                        content="superseded event",
                        replaced_at=utc_now_aware(),
                        parent_call_id="discarded-parent",
                        root_call_id="discarded-root",
                        extra_metadata={},
                    )
                )
            session.add_all(history)
            await session.execute(
                sa.update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(
                    next_conversation_part_seq=covered_seq + 3,
                )
            )

        root = f"checkpoint_root_{uuid4().hex}"
        summarizer = _ControlledSummarizer()
        summarizers.append(summarizer)
        manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=1), llm_service=summarizer)
        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id=root,
            parent_call_id=None,
            user_id=principal.user_id,
            message_id=covered_id,
            agent_id=agent_id,
        ) as run:
            assert run is not None
            lease = current_root_turn()
            assert lease is not None
            with bind_response_root(root):
                history = await rebuild(conversation_id, min_seq=1 if previous else None)
                if previous:
                    history.insert(0, {"role": "user", "content": conversation_summary_event(previous["summary_text"])})
                replay_tool_result_evictions(
                    history, await ConversationService.get_tool_result_eviction_watermark(conversation_id, None)
                )
                task = asyncio.create_task(
                    manager.compact_history(
                        history,
                        request=SummaryRequest(model="openrouter/openai/gpt-5.4"),
                        conversation_id=conversation_id,
                        persist_checkpoint=True,
                        checkpoint_scope_key=None,
                        root_call_id=root,
                        trigger_reason="test",
                    )
                )
                tasks.append(task)
                if mode == "markers":
                    summarizer.finish.set()
                else:
                    await asyncio.wait_for(summarizer.started.wait(), timeout=10)
                    assert not task.done(), "the root turn resumed before summarization finished"
                if mode != "markers":
                    before_checkpoint, before_events = await _checkpoint_and_events(conversation_id)
                    assert before_checkpoint == previous
                    assert all(event["replaced_at"] is not None for event in before_events)
                if mode == "prefix":
                    updated = await ConversationPartStore(database).update_conversation_part(
                        covered_id,
                        {"content": "changed covered source"},
                        bump_conversation_activity=True,
                    )
                    assert updated is not None
                else:
                    before = await ConversationService.get_conversation(conversation_id)
                    assert before is not None
                    seq = await conversation_part_store.reserve_conversation_part_seq_block(
                        conversation_id, block_size=1
                    )
                    response = await ExecutionService.record_agent_text_segment(
                        conversation_id=conversation_id,
                        call_id=root,
                        parent_call_id=None,
                        root_call_id=root,
                        content="normal response",
                        seq=seq,
                        status="completed",
                        completed_at=utc_now_aware(),
                    )
                    updated = await ConversationPartStore(database).update_conversation_part(
                        response.id,
                        {"content": "normal final response"},
                        bump_conversation_activity=True,
                    )
                    assert updated is not None
                    after = await ConversationService.get_conversation(conversation_id)
                    assert after is not None and after.replay_version > before.replay_version
                with monkeypatch.context() as fault:
                    if mode == "atomic":
                        original = conversation_part_queries.insert_conversation_part_in_session

                        async def fail_visible(session, part, *, commit):
                            if part.id == visible_id:
                                raise RuntimeError("injected visible-event failure")
                            return await original(session, part, commit=commit)

                        fault.setattr(conversation_part_queries, "insert_conversation_part_in_session", fail_visible)
                    summarizer.finish.set()
                    if mode in {"prefix", "atomic"}:
                        with pytest.raises(RuntimeError, match="history changed|injected visible-event failure"):
                            await asyncio.wait_for(task, 15)
                    else:
                        result = await asyncio.wait_for(task, 15)
                        expected_summary = "prior summary" if mode == "markers" else "controlled summary"
                        assert expected_summary in result[0]["content"]
                        if mode == "markers":
                            assert summarizer.prompts == []
                assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None
        checkpoint, events = await _checkpoint_and_events(conversation_id)
        return conversation_id, root, checkpoint, events, previous

    try:
        async with get_async_session() as session, session.begin():
            session.add(Agent(id=agent_id, name=agent_id, created_by_user_id=principal.user_id, is_system_agent=False))
        for case in ("tail", "window", "markers", "legacy_window", "legacy_markers", "prefix", "atomic"):
            conversation_id, root, checkpoint, events, previous = await run_case(case)
            mode = case.removeprefix("legacy_")
            if mode in {"tail", "window", "markers"}:
                assert checkpoint is not None
                assert checkpoint["summary_text"] == ("prior summary" if mode == "markers" else "controlled summary")
                assert checkpoint["covered_until_seq"] == (2 if mode in {"window", "markers"} else 1)
                assert len(events) == 2
                visible = next(event for event in events if event["id"].startswith("ctx_compaction_visible_"))
                hidden = next(event for event in events if not event["id"].startswith("ctx_compaction_visible_"))
                assert visible["replaced_at"] is None and visible["parent_call_id"] is None
                assert visible["root_call_id"] == root
                assert visible["extra_metadata"]["summary_text"] == checkpoint["summary_text"]
                assert hidden["replaced_at"] is None
                assert hidden["extra_metadata"]["covered_until_seq"] == checkpoint["covered_until_seq"]
            else:
                assert checkpoint == previous
                if mode == "atomic":
                    assert events == []
                else:
                    assert len(events) == 1 and events[0]["replaced_at"] is not None
    finally:
        for summarizer in summarizers:
            summarizer.finish.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            async with get_async_session() as session, session.begin():
                await session.execute(sa.delete(Conversation).where(Conversation.id.in_(conversation_ids)))
                await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
        finally:
            clear_context()
