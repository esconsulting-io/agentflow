"""Protect the conversation stream wire payload against structural truncation."""

from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest
from sqlalchemy import delete, update

from agentflow_core.app.endpoints import conversation_streams
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Conversation, ConversationGrant, ConversationPart

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_conversation_stream_delivers_nested_event_content_unchanged(processing_tenant, monkeypatch, tmp_path):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.endpoints import conversations
    from tests.fixtures.principals import authenticated_principal_fixture

    db = await get_database()
    conversation_id, root_call_id, tool_call_id, text_id = [uuid4().hex for _ in range(4)]
    principal = authenticated_principal_fixture(user_id=f"stream-{uuid4()}", tenant_name=processing_tenant)
    nested_input = {
        "questions": [
            {
                "id": "region",
                "options": [{"value": "emea", "label": "EMEA", "detail": {"countries": ["DE", "FR"]}}],
            }
        ]
    }
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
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
                    id=text_id,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=2,
                    call_id=root_call_id,
                    root_call_id=root_call_id,
                    content="Pick one.",
                    status="streaming",
                    extra_metadata={"stream_state": "streaming"},
                    started_at=now,
                ),
            ]
        )
        await session.commit()
    # Drive one real persisted completion after the first public frame. Keep the
    # actual source/projection/delta and HTTP/SSE encoder in this test's path.
    open_stream = conversation_streams.open_conversation_stream

    async def finish_after_snapshot(stream_events):
        async for event in stream_events:
            yield event
            if event["type"] == "conversation_snapshot":
                async with db.async_session_factory() as session:
                    await session.execute(
                        update(ConversationPart)
                        .where(ConversationPart.id == text_id)
                        .values(
                            status="completed",
                            feedback="thumbs_up",
                            feedback_updated_at=now,
                            extra_metadata={"stream_state": "completed"},
                        )
                    )
                    await session.commit()

    async def open_finishing_stream(*args, **kwargs):
        return finish_after_snapshot(await open_stream(*args, **kwargs))

    monkeypatch.setattr(conversation_streams, "open_conversation_stream", open_finishing_stream)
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
    assert [event["type"] for event in events] == [
        "conversation_snapshot",
        "conversation_update",
        "conversation_stream_complete",
    ]
    from jsonschema import Draft202012Validator

    from agentflow_core.app.openapi_schema import document_sse_models
    from agentflow_core.app.schemas.conversation_stream import ConversationStreamEvent

    schema = document_sse_models(app.openapi())
    media = schema["paths"]["/conversations/{conversation_id}/stream"]["get"]["responses"]["200"]["content"]
    assert set(media) == {"text/event-stream"}
    assert media["text/event-stream"]["x-sse-data-schema"] == {"$ref": "#/components/schemas/ConversationStreamEvent"}
    # Validate actual encoded wire, including every recursive component ref.
    validator = Draft202012Validator(
        {"$ref": "#/components/schemas/ConversationStreamEvent", "components": schema["components"]}
    )
    for event in events:
        validator.validate(event)
        assert ConversationStreamEvent.model_validate(event).model_dump(exclude_unset=True) == event
    from pydantic import ValidationError

    invalid = {**events[0], "seq": "private-transcript-sentinel"}
    with pytest.raises(ValidationError) as refused:
        ConversationStreamEvent.model_validate(invalid)
    assert "private-transcript-sentinel" not in str(refused.value)
    patch = events[1]["content"]["delta"]["changed_parts"]
    assert patch == [
        {
            "id": text_id,
            "part_type": "agent_text",
            "seq": 2,
            "status": "completed",
            "feedback": "thumbs_up",
            "feedback_updated_at": now.isoformat(),
        }
    ]
    assert events[0]["seq"] == events[1]["seq"] == 2
    assert events[0]["event_id"] != events[1]["event_id"]
    assert events[2]["event_id"] == events[1]["event_id"] + ":complete"
    (tmp_path / "frames.json").write_text(json.dumps(events))
    messages = events[0]["content"]["messages"]
    tool_start = next(
        event
        for message in messages
        for event in message.get("unifiedEvents", [])
        if event["type"] == "start" and event["call_id"] == tool_call_id
    )
    assert tool_start["content"] == {"input": nested_input}
    assert messages == timeline.json()["messages"]
