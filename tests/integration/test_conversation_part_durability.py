"""Integration tests for conversation-part persistence durability.

Exercises real PostgreSQL behaviour for two durability fixes:

* tool-completion outbox apply reserves the response seq at apply time, so a
  payload that no longer carries a stale local seq survives intervening
  commits without colliding on the unique conversation-seq index; and
* a regenerate cascade drives the artifacts its replaced parts streamed to a
  terminal status instead of leaving them live and detached.
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation, ConversationPart
from framework.database.postgresql import PostgreSQLDatabase
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_response_part_id
from framework.services.execution_service import ExecutionService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _make_database() -> PostgreSQLDatabase:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


async def test_tool_completion_reserves_response_seq_after_intervening_commits() -> None:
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
    request_part_id = f"call_{suffix}"

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                title="durable seq test",
                extra_metadata={},
                next_conversation_part_seq=1,
            )
        )
        session.add(
            ConversationPart(
                id=request_part_id,
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=0,
                tool_name="some_tool",
                status="running",
                display_metadata={},
                extra_metadata={},
            )
        )
        await session.commit()

    # Intervening parts land before the tool completion applies, advancing the
    # conversation's seq counter past the request row's neighbourhood.
    for offset in range(1, 4):
        async with database.async_session_factory() as session:
            reserved = await database.reserve_conversation_part_seq_block(conversation_id, block_size=1)
            session.add(
                ConversationPart(
                    id=f"seg_{suffix}_{offset}",
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=reserved,
                    content=f"intervening {offset}",
                    display_metadata={},
                    extra_metadata={},
                )
            )
            await session.commit()

    # Apply the (delayed) tool completion with NO seq in the payload — exactly
    # what the outbox handler passes now.
    response = await ExecutionService.complete_execution_part(
        part_id=request_part_id,
        output_data={"ok": True},
        status="completed",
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


async def test_regenerate_supersedes_streamed_artifacts() -> None:
    """Regenerate must drive a replaced part's artifacts to a terminal status."""
    # Imported lazily to avoid the artifact_service import cycle at module load.
    from framework.services.artifact_service import ArtifactService

    database = await _make_database()
    suffix = uuid4().hex
    conversation_id = f"test_regen_art_{suffix}"
    user_part_id = f"user_{suffix}"
    assistant_part_id = f"asst_{suffix}"

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                title="regenerate artifact test",
                extra_metadata={},
                next_conversation_part_seq=2,
            )
        )
        session.add_all(
            [
                ConversationPart(
                    id=user_part_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=0,
                    content="please draft an email",
                    display_metadata={},
                    extra_metadata={},
                ),
                ConversationPart(
                    id=assistant_part_id,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=1,
                    content="here is your draft",
                    display_metadata={},
                    extra_metadata={},
                ),
            ]
        )
        await session.commit()

    # Artifact streamed by the assistant turn that the regenerate replaces.
    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type="draft_email",
        content={"to": ["a@example.com"], "subject": "hi", "body": "draft"},
        created_by_part_id=assistant_part_id,
        state={"stream_status": "complete"},
        validate_content=False,
    )

    replaced = await ConversationService.mark_parts_replaced_from_seq(
        conversation_id=conversation_id,
        from_seq=0,
    )
    assert replaced == 2

    refreshed = await ArtifactService.get_artifact(artifact.id)
    assert refreshed is not None
    assert refreshed.state.get("stream_status") == "error"
