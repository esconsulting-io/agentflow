"""Protect the conversation stream wire payload against structural truncation."""

from datetime import datetime
import json
from uuid import uuid4

import pytest
from sqlalchemy import delete

from framework.database.connection import get_database
from framework.database.migration_models import Conversation, ConversationGrant, ConversationPart

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_conversation_stream_delivers_nested_event_content_unchanged(processing_tenant):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.endpoints import conversations
    from tests.fixtures.principals import authenticated_principal_fixture

    db = await get_database()
    conversation_id, root_call_id, tool_call_id = [uuid4().hex for _ in range(3)]
    principal = authenticated_principal_fixture(user_id=f"stream-{uuid4()}", tenant_name=processing_tenant)
    nested_input = {
        "questions": [
            {
                "id": "region",
                "options": [{"value": "emea", "label": "EMEA", "detail": {"countries": ["DE", "FR"]}}],
            }
        ]
    }
    now = datetime(2026, 1, 1)
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat"))
        await session.flush()
        session.add_all(
            [
                ConversationGrant(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id=principal.user_id,
                    access_level="owner",
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=0,
                    content="Which region?",
                    started_at=now,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    part_type="tool_request",
                    seq=1,
                    call_id=tool_call_id,
                    parent_call_id=root_call_id,
                    root_call_id=root_call_id,
                    tool_name="ask_questions",
                    input_data=nested_input,
                    status="completed",
                    started_at=now,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=2,
                    call_id=root_call_id,
                    root_call_id=root_call_id,
                    content="Pick one.",
                    status="completed",
                    started_at=now,
                ),
            ]
        )
        await session.commit()
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            timeline = await client.get(f"/conversations/{conversation_id}/timeline")
            async with client.stream("GET", f"/conversations/{conversation_id}/stream") as response:
                assert response.status_code == 200
                events = [json.loads(line[6:]) async for line in response.aiter_lines() if line.startswith("data: ")]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()

    assert timeline.status_code == 200
    assert [event["type"] for event in events] == ["conversation_snapshot", "conversation_stream_complete"]
    messages = events[0]["content"]["messages"]
    tool_start = next(
        event
        for message in messages
        for event in message.get("unifiedEvents", [])
        if event["type"] == "start" and event["call_id"] == tool_call_id
    )
    assert tool_start["content"] == {"input": nested_input}
    assert messages == timeline.json()["messages"]
