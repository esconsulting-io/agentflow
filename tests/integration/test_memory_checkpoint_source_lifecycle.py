"""Real root lifecycle proof for source-bound, atomic background checkpoints."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryCheckpoint,
    MemoryConfig,
    build_memory_checkpoint_fingerprint,
)
from framework.agents.history_rebuilder import rebuild
from framework.agents.hydration_retention import replay_tool_result_evictions
from framework.context.tool_context import clear_context
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import Agent, Conversation, ConversationPart
from framework.prompts.system_context import conversation_summary_event
from framework.services.agent_chat_runtime import settle_conversation_run
from framework.services.conversation_root_turn_service import current_root_turn
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


class _ControlledSummarizer:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.finish = asyncio.Event()

    async def create_chat_completion(self, **_kwargs):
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


@pytest.mark.asyncio
async def test_background_checkpoint_requires_same_canonical_prefix_and_commits_events_atomically(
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

    def spawn(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr("framework.agents.conversation_memory.fire_and_forget", spawn)

    async def run_case(mode: str) -> tuple[str, str, dict | None, list[dict], dict | None]:
        previous = (
            MemoryCheckpoint(
                summary_text="prior summary",
                covered_until_seq=1,
                fingerprint=build_memory_checkpoint_fingerprint(keep_messages=1, summary_model="openai/gpt-5.4"),
            ).model_dump()
            if mode == "window"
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
        # Only pre-existing business history is seeded. Runs, leases, and new assistant writes are real owners below.
        async with get_async_session() as session, session.begin():
            history = [
                ConversationPart(
                    id=covered_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=covered_seq,
                    content="covered source",
                    extra_metadata={},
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
                        replaced_at=utc_now_naive(),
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
            generation = lease.authority.generation
            with bind_response_root(root):
                history = await rebuild(conversation_id, min_seq=1 if previous else None)
                if previous:
                    history.insert(0, {"role": "user", "content": conversation_summary_event(previous["summary_text"])})
                replay_tool_result_evictions(
                    history, await ConversationService.get_tool_result_eviction_watermark(conversation_id, None)
                )
                await manager.manage_conversation_history(
                    history,
                    conversation_id=conversation_id,
                    persist_checkpoint=True,
                    checkpoint_scope_key=None,
                    allow_background_cold_start=True,
                    summarize_even_if_under_limit=True,
                    root_call_id=root,
                )
                await asyncio.wait_for(summarizer.started.wait(), timeout=10)
                if mode == "prefix":
                    updated = await database.update_conversation_part(
                        covered_id,
                        {"content": "changed covered source"},
                        bump_conversation_activity=True,
                    )
                    assert updated is not None
                else:
                    before = await ConversationService.get_conversation(conversation_id)
                    assert before is not None
                    seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
                    response = await ExecutionService.record_agent_text_segment(
                        conversation_id=conversation_id,
                        call_id=root,
                        parent_call_id=None,
                        root_call_id=root,
                        content="normal response",
                        seq=seq,
                        status="completed",
                        completed_at=utc_now_naive(),
                    )
                    updated = await database.update_conversation_part(
                        response.id,
                        {"content": "normal final response"},
                        bump_conversation_activity=True,
                    )
                    assert updated is not None
                    after = await ConversationService.get_conversation(conversation_id)
                    assert after is not None and after.replay_version > before.replay_version
                assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None
        # The summary finishes only after the genuine root has normally settled and its lease has released.
        if mode == "head":
            later_root = f"later_root_{uuid4().hex}"
            async with standalone_conversation_writer(
                conversation_id=conversation_id,
                call_id=later_root,
                parent_call_id=None,
                user_id=principal.user_id,
                message_id=None,
                agent_id=agent_id,
            ) as later_run:
                assert later_run is not None
                later_lease = current_root_turn()
                assert later_lease is not None and later_lease.authority.generation > generation
                with bind_response_root(later_root):
                    assert (
                        await settle_conversation_run(run_id=later_run.id, status="completed", error_info=None) is None
                    )
        with monkeypatch.context() as fault:
            if mode == "atomic":
                original = database._insert_conversation_part_in_session

                async def fail_visible(session, part, *, commit):  # noqa: ANN001
                    if part.id == visible_id:
                        raise RuntimeError("injected visible-event failure")
                    return await original(session, part, commit=commit)

                fault.setattr(database, "_insert_conversation_part_in_session", fail_visible)
            summarizer.finish.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        checkpoint, events = await _checkpoint_and_events(conversation_id)
        return conversation_id, root, checkpoint, events, previous

    try:
        async with get_async_session() as session, session.begin():
            session.add(Agent(id=agent_id, name=agent_id, created_by_user_id=principal.user_id, is_system_agent=False))
        for mode in ("tail", "window", "prefix", "head", "atomic"):
            conversation_id, root, checkpoint, events, previous = await run_case(mode)
            if mode in {"tail", "window"}:
                assert checkpoint is not None
                assert checkpoint["summary_text"] == "controlled summary"
                assert checkpoint["covered_until_seq"] == (2 if mode == "window" else 1)
                assert len(events) == 2
                visible = next(event for event in events if event["id"].startswith("ctx_compaction_visible_"))
                hidden = next(event for event in events if not event["id"].startswith("ctx_compaction_visible_"))
                assert visible["replaced_at"] is None and visible["parent_call_id"] is None
                assert visible["root_call_id"] == root
                assert visible["extra_metadata"]["summary_text"] == "controlled summary"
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
