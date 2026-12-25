"""Integration tests for conversation-part persistence durability.

Exercises real PostgreSQL behaviour for three durability fixes:

* tool-completion outbox apply reserves the response seq at apply time, so a
  payload that no longer carries a stale local seq survives intervening
  commits without colliding on the unique conversation-seq index;
* a regenerate cascade drives the artifacts its replaced parts streamed to a
  terminal status instead of leaving them live and detached; and
* a NUL inside model-emitted tool arguments, tool output, or assistant text is
  persisted as U+FFFD instead of failing the write and dropping the row.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ArtifactModel, Conversation, ConversationPart
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    build_execution_part_id,
    build_execution_response_part_id,
)
from agentflow_core.guardrails.response_remediation import PublishedAnswer, replace_published_answer
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.outbox_service import enqueue_outbox_and_apply
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.workers.outbox_handlers import register_default_outbox_handlers
from tests.utils.response_replacement import mark_conversation_parts_replaced_by_root_call_ids

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def _make_database() -> PostgreSQLSessionPool:
    return await get_database()


@asynccontextmanager
async def _actual_writer(conversation_id: str, root_call_id: str):
    async with standalone_conversation_writer(
        conversation_id=conversation_id,
        call_id=root_call_id,
        parent_call_id=None,
        user_id=get_user_id(),
        message_id=None,
        agent_id=get_agent_id(),
    ) as run:
        assert run is not None
        with bind_response_root(root_call_id):
            yield
            assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None


@pytest.mark.parametrize("kept_variant", [0, 1])
async def test_compare_selection_preserves_shared_prompt(processing_tenant, kept_variant: int) -> None:
    """Discarding either answer keeps the shared prompt available after reload."""
    database = await _make_database()
    suffix = uuid4().hex
    conversation_id = f"compare_{suffix}"
    root_ids = [f"agent_{suffix}", f"agent_{suffix}__v1"]
    user_part_id = f"user_{suffix}"
    async with database.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat", title="Compare notes", extra_metadata={}))
        await session.flush()
        session.add_all(
            [
                ConversationPart(
                    id=user_part_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=0,
                    content="Draft a short note to Maya.",
                    root_call_id=root_ids[0],
                    display_metadata={},
                    extra_metadata={},
                ),
                *[
                    ConversationPart(
                        id=f"answer_{suffix}_{index}",
                        conversation_id=conversation_id,
                        part_type="agent_text",
                        seq=index + 1,
                        content=f"Note alternative {index + 1}",
                        root_call_id=root_id,
                        display_metadata={},
                        extra_metadata={},
                    )
                    for index, root_id in enumerate(root_ids)
                ],
            ]
        )
        await session.commit()

    discarded_variant = 1 - kept_variant
    replaced = await mark_conversation_parts_replaced_by_root_call_ids(
        ConversationPartStore(database), conversation_id, [root_ids[discarded_variant]]
    )
    async with database.async_session_factory() as session:
        active_ids = (
            (
                await session.execute(
                    ConversationPart.__table__.select().where(
                        ConversationPart.conversation_id == conversation_id,
                        ConversationPart.replaced_at.is_(None),
                    )
                )
            )
            .mappings()
            .all()
        )
    assert {row["id"] for row in active_ids} == {user_part_id, f"answer_{suffix}_{kept_variant}"}
    assert replaced == [(f"answer_{suffix}_{discarded_variant}", None)]


async def test_tool_completion_reserves_response_seq_after_intervening_commits(owned_agent_runtime) -> None:
    """A delayed outbox apply must reserve a fresh seq, not reuse a stale one.

    Mirrors the tool-completion outbox path: the request row is created at one
    seq, other parts then commit (advancing ``next_conversation_part_seq``),
    and only afterwards does ``complete_execution_part`` apply. With no seq in
    the payload the response row reserves the current ``next_conversation_part_seq``,
    so it can never collide with the unique ``idx_cp_conversation_seq`` and
    park the outbox row forever.
    """
    database = await _make_database()
    suffix = uuid4().hex
    conversation_id = f"test_dur_seq_{suffix}"
    call_id = f"call_{suffix}"
    root_call_id = f"root_{suffix}"
    request_part_id = build_execution_part_id(conversation_id, call_id)

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="durable seq test",
                owner_user_id=get_user_id(),
                agent_id=get_agent_id(),
                extra_metadata={},
                next_conversation_part_seq=1,
            )
        )
        await session.commit()
    owner_id = get_user_id()
    assert owner_id is not None
    await ConversationService.upsert_grant(
        conversation_id=conversation_id,
        grantee_type="user",
        grantee_id=owner_id,
        access_level="editor",
        granted_by_user_id=owner_id,
    )

    async with _actual_writer(conversation_id, root_call_id):
        request = await ExecutionService.start_execution_part(
            call_id=call_id,
            conversation_id=conversation_id,
            part_type="tool_request",
            tool_name="some_tool",
            input_data={},
            seq=0,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            status="running",
        )
        assert request.started_at is not None
        started_at = request.started_at
        # Intervening commits advance the sequence before delayed completion.
        for offset in range(1, 4):
            reserved = await ConversationPartStore(database).reserve_conversation_part_seq_block(
                conversation_id, block_size=1
            )
            await ExecutionService.record_agent_text_segment(
                conversation_id=conversation_id,
                call_id=root_call_id,
                parent_call_id=None,
                root_call_id=root_call_id,
                seq=reserved,
                part_id=f"seg_{suffix}_{offset}",
                content=f"intervening {offset}",
            )
        response = await ExecutionService.complete_execution_part(
            part_id=request_part_id,
            output_data={"ok": True},
            status="completed",
            completed_at=started_at + timedelta(seconds=1),
        )

    assert response is not None
    response_part_id = build_execution_response_part_id(request_part_id)
    assert response.id == response_part_id

    async with database.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    ConversationPart.__table__.select().where(ConversationPart.conversation_id == conversation_id)
                )
            )
            .mappings()
            .all()
        )
    seqs = sorted(row["seq"] for row in rows)
    # No duplicate seqs (the response reserved a fresh one rather than reusing
    # the stale request-neighbour seq) and the response sits past the
    # intervening parts.
    assert len(seqs) == len(set(seqs)), f"duplicate seqs persisted: {seqs}"
    response_row = next(row for row in rows if row["id"] == response_part_id)
    assert response_row["seq"] >= 4


async def test_regenerate_supersedes_replaced_turn_artifacts(owned_agent_runtime) -> None:
    """Regenerate must drive the discarded turn's artifacts to a terminal status.

    Artifacts stamp ``created_by_part_id`` from the producing agent ``call_id``
    in two schemes — streamed artifacts use ``artifact_creator_part_id(call_id)``
    while tool/automation artifacts use the raw ``call_id`` — and the part rows
    carry that ``call_id`` (never the artifact's ``created_by_part_id`` string).
    Both schemes must be superseded; an artifact from a different, still-active
    turn must not be.
    """
    # Imported lazily to avoid the artifact_service import cycle at module load.
    from agentflow_core.artifacts.artifact_service import ArtifactService, artifact_creator_part_id

    database = await _make_database()
    suffix = uuid4().hex
    conversation_id = f"test_regen_art_{suffix}"
    artifact_type = f"regen_art_{suffix}"
    replaced_call_id = f"call_replaced_{suffix}"
    active_call_id = f"call_active_{suffix}"

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="regenerate artifact test",
                owner_user_id=get_user_id(),
                agent_id=get_agent_id(),
                extra_metadata={},
                next_conversation_part_seq=4,
            )
        )
        session.add(
            ArtifactModel(
                id=uuid4(),
                name=artifact_type,
                description="Regenerate artifact lifecycle probe",
                label="Regenerate artifact",
            )
        )
        session.add_all(
            [
                ConversationPart(
                    id=f"active_text_{suffix}",
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=0,
                    content="prior, still-active turn",
                    call_id=active_call_id,
                    display_metadata={},
                    extra_metadata={},
                ),
                ConversationPart(
                    id=f"user_{suffix}",
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=1,
                    content="please draft an email and an automation",
                    display_metadata={},
                    extra_metadata={},
                ),
                ConversationPart(
                    id=f"asst_text_{suffix}",
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=2,
                    content="here is your draft",
                    call_id=replaced_call_id,
                    display_metadata={},
                    extra_metadata={},
                ),
                ConversationPart(
                    id=f"asst_tool_{suffix}",
                    conversation_id=conversation_id,
                    part_type="tool_request",
                    seq=3,
                    content="create_automation",
                    call_id=replaced_call_id,
                    display_metadata={},
                    extra_metadata={},
                ),
            ]
        )
        await session.commit()
    owner_id = get_user_id()
    assert owner_id is not None
    await ConversationService.upsert_grant(
        conversation_id=conversation_id,
        grantee_type="user",
        grantee_id=owner_id,
        access_level="editor",
        granted_by_user_id=owner_id,
    )

    async with _actual_writer(conversation_id, f"regenerate_{suffix}"):
        # Streamed artifact: created_by_part_id == artifact_creator_part_id(call_id).
        streamed = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content={"to": ["a@example.com"], "subject": "hi", "body": "draft"},
            created_by_part_id=artifact_creator_part_id(replaced_call_id),
            state={"stream_status": "complete"},
            validate_content=False,
        )
        # Tool/automation artifact: created_by_part_id == raw call_id.
        raw = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content={"to": ["b@example.com"], "subject": "bye", "body": "draft2"},
            created_by_part_id=replaced_call_id,
            state={"stream_status": "complete"},
            validate_content=False,
        )
        # Internal-tool artifact (html_canvas/model_council/podcast/...): created_by_part_id
        # is the user-message part id, which is one of the replaced part row ids.
        internal_tool = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content={"to": ["d@example.com"], "subject": "canvas", "body": "draft3"},
            created_by_part_id=f"user_{suffix}",
            state={"stream_status": "complete"},
            validate_content=False,
        )
        # Artifact from the earlier, still-active turn — must be left untouched.
        untouched = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content={"to": ["c@example.com"], "subject": "keep", "body": "active"},
            created_by_part_id=artifact_creator_part_id(active_call_id),
            state={"stream_status": "complete"},
            validate_content=False,
        )

        # Regenerate from the user message: replaces seqs 1..3, leaves seq 0 active.
        replaced = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=1,
        )
        assert replaced == 3

    refreshed_streamed = await ArtifactService.get_artifact(streamed.id)
    refreshed_raw = await ArtifactService.get_artifact(raw.id)
    refreshed_internal_tool = await ArtifactService.get_artifact(internal_tool.id)
    refreshed_untouched = await ArtifactService.get_artifact(untouched.id)
    assert refreshed_streamed is not None
    assert refreshed_raw is not None
    assert refreshed_internal_tool is not None
    assert refreshed_untouched is not None
    assert refreshed_streamed.state.get("stream_status") == "error"
    assert refreshed_raw.state.get("stream_status") == "error"
    assert refreshed_internal_tool.state.get("stream_status") == "error"
    assert refreshed_untouched.state.get("stream_status") == "complete"


async def test_model_output_with_nul_characters_persists_as_replacement_characters(owned_agent_runtime) -> None:
    """A model-emitted NUL must not drop the tool call or the assistant text from the conversation trace.

    Postgres rejects NUL in text and the ``\\u0000`` escape in jsonb. Before the
    fix the tool_request INSERT raised ``UntranslatableCharacterError`` (the
    request row was lost and its completion never written), a NUL in tool output
    failed the ``persistence_outbox`` INSERT that carries the completion, and a
    NUL in streamed assistant text failed the checkpoint UPDATE.
    """
    register_default_outbox_handlers()
    database = await _make_database()
    suffix = uuid4().hex
    conversation_id = f"test_nul_{suffix}"
    call_id = f"call_{suffix}"
    text_part_id = f"seg_{suffix}"
    root_call_id = f"agent_{suffix}"
    request_part_id = build_execution_part_id(conversation_id, call_id)

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="nul test",
                owner_user_id=get_user_id(),
                agent_id=get_agent_id(),
                extra_metadata={},
                next_conversation_part_seq=3,
            )
        )
        await session.commit()
    owner_id = get_user_id()
    assert owner_id is not None
    await ConversationService.upsert_grant(
        conversation_id=conversation_id,
        grantee_type="user",
        grantee_id=owner_id,
        access_level="editor",
        granted_by_user_id=owner_id,
    )

    async with _actual_writer(conversation_id, root_call_id):
        await ConversationPartStore(database).create_conversation_part(
            ConversationPartData(
                id=request_part_id,
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=0,
                call_id=call_id,
                parent_call_id=root_call_id,
                root_call_id=root_call_id,
                tool_name="load_wiki",
                input_data={"cursor": "\x00", "paths": ["a\x00b", 3, None], "k\x00": {"limit": 20}},
                status="running",
                display_metadata={},
                extra_metadata={},
            )
        )
        await enqueue_outbox_and_apply(
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": request_part_id,
                "output_data": {"page": "line\x00\x00end"},
                "error_info": None,
                "status": "completed",
                "extra_metadata": {},
                "completed_at": utc_now_aware().isoformat(),
            },
        )
        await ExecutionService.begin_assistant_message_state(
            conversation_id=conversation_id,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            seq=1,
            part_id=text_part_id,
        )
        await ExecutionService.checkpoint_assistant_message_state(
            part_id=text_part_id, content="done\x00", stream_state="completed"
        )

    async with database.async_session_factory() as session:
        rows = (
            await session.execute(
                sa.text(
                    "SELECT id, part_type, status, content, input_data, output_data FROM conversation_parts "
                    "WHERE conversation_id = :conversation_id ORDER BY seq"
                ),
                {"conversation_id": conversation_id},
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        (
            request_part_id,
            "tool_request",
            "completed",
            None,
            {"cursor": "\ufffd", "paths": ["a\ufffdb", 3, None], "k\ufffd": {"limit": 20}},
            None,
        ),
        (text_part_id, "agent_text", "completed", "done\ufffd", None, None),
        (
            build_execution_response_part_id(request_part_id),
            "tool_response",
            "completed",
            None,
            None,
            {"page": "line\ufffd\ufffdend"},
        ),
    ]


async def test_background_guardrail_updates_only_the_active_answer(owned_agent_runtime) -> None:
    """A late verdict cannot mutate either a retired response or its regenerated replacement."""
    database = await _make_database()
    suffix = uuid4().hex
    conversation_id = f"guardrail_{suffix}"
    root = f"agent_{suffix}"
    part_id = f"answer_{suffix}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="Guardrail test",
                owner_user_id=get_user_id(),
                agent_id=get_agent_id(),
                extra_metadata={},
                next_conversation_part_seq=5,
            )
        )
        await session.flush()
        session.add(
            ConversationPart(
                id=part_id,
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                root_call_id=root,
                content="original",
                display_metadata={},
                extra_metadata={"final_response": True},
            )
        )
    tenant = owned_agent_runtime.identity.tenant_id
    assert tenant is not None
    assert await replace_published_answer(
        PublishedAnswer(tenant=tenant, conversation_id=conversation_id, root_call_id=root, seq=1, content="original"),
        replacement="corrected",
        metadata={"guardrail_block": False},
    )
    # Regenerate a different, still-unreviewed answer while its verdict is pending.
    pending_root = f"{root}_pending"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            ConversationPart(
                id=f"{part_id}_pending",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=2,
                root_call_id=pending_root,
                content="pending",
                display_metadata={},
                extra_metadata={"final_response": True},
            )
        )
    new_root = f"{root}_new"
    new_input_id = f"user_{suffix}"
    new_answer_id = f"{part_id}_new"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            ConversationPart(
                id=new_input_id,
                conversation_id=conversation_id,
                part_type="user",
                seq=3,
                root_call_id=new_root,
                content="regenerate the answer",
                display_metadata={},
                extra_metadata={},
            )
        )
    owner_id = get_user_id()
    assert owner_id is not None
    await ConversationService.upsert_grant(
        conversation_id=conversation_id,
        grantee_type="user",
        grantee_id=owner_id,
        access_level="editor",
        granted_by_user_id=owner_id,
    )
    async with _actual_writer(conversation_id, new_root):
        assert (
            await ConversationService.mark_parts_replaced_from_seq(conversation_id, 2, preserve_part_id=new_input_id)
            == 1
        )
        await ExecutionService.begin_assistant_message_state(
            conversation_id=conversation_id,
            call_id=new_root,
            parent_call_id=None,
            root_call_id=new_root,
            seq=4,
            part_id=new_answer_id,
        )
        await ExecutionService.checkpoint_assistant_message_state(
            part_id=new_answer_id, content="regenerated", stream_state="completed"
        )
    assert not await replace_published_answer(
        PublishedAnswer(
            tenant=tenant, conversation_id=conversation_id, root_call_id=pending_root, seq=2, content="pending"
        ),
        replacement="late failure",
        metadata={"guardrail_block": True},
    )
    async with database.async_session_factory() as session:
        rows = (
            await session.execute(
                sa.select(ConversationPart.id, ConversationPart.content, ConversationPart.replaced_at)
                .where(ConversationPart.conversation_id == conversation_id)
                .order_by(ConversationPart.seq)
            )
        ).all()
    assert [(row.id, row.content, row.replaced_at is not None) for row in rows] == [
        (part_id, "corrected", False),
        (f"{part_id}_pending", "pending", True),
        (new_input_id, "regenerate the answer", False),
        (new_answer_id, "regenerated", False),
    ]
