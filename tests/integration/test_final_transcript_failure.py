"""An accepted provider response cannot make a failed durable final write look successful."""

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.llm.providers import litellm_transport
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import (
    _events,
    _lease_owner,
    _run_row,
    chat,  # noqa: F401
    lease_released,  # noqa: F401
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_terminal_transcript_failure_fails_the_run_but_keeps_the_accepted_provider_charge(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    lease_released,  # noqa: F811
    monkeypatch,
):
    client, agent_id, conversation_id = chat
    real_checkpoint = ExecutionService.checkpoint_assistant_message_state
    failures = []

    async def checkpoint(**kwargs):
        if (kwargs.get("extra_metadata") or {}).get("final_response"):
            failures.append(kwargs["part_id"])
            raise RuntimeError("terminal transcript unavailable")
        return await real_checkpoint(**kwargs)

    monkeypatch.setattr(ExecutionService, "checkpoint_assistant_message_state", checkpoint)
    message_id = str(uuid4())
    response = await client.post(
        f"/api/v1/agents/{agent_id}/chat",
        json={"message": "Answer once.", "message_id": message_id, "conversation_id": conversation_id, "stream": True},
    )
    assert response.status_code == 200, response.text  # The SSE response was already open.
    errors = [event for event in _events(response) if event["type"] == "error"]
    assert [event["content"]["error_type"] for event in errors] == ["RuntimeError"]
    run = await _run_row(conversation_id, message_id)
    assert run.status == "failed"
    assert run.error_info["error_type"] == "RuntimeError"
    assert len(failures) == len(fake_lab_provider) == 1  # Never retry a paid response to repair storage.
    parts = await ConversationService.get_conversation_parts(conversation_id)
    segments = [part for part in parts if part.id == failures[0]]
    assert len(segments) == 1
    assert segments[0].content == "Durable answer."
    assert segments[0].extra_metadata["stream_state"] == "failed_partial"
    await asyncio.wait_for(lease_released.wait(), timeout=5)
    assert await _lease_owner(conversation_id) is None
    async with get_async_session() as session:
        recorded = (
            await session.execute(
                sa.text("SELECT success,total_cost_usd FROM llm_usage_events WHERE conversation_id=:id"),
                {"id": conversation_id},
            )
        ).all()
    assert len(recorded) == 1
    assert recorded[0].success is True  # Provider completion and transcript completion are different outcomes.
    assert recorded[0].total_cost_usd > 0


async def test_pre_tool_transcript_failure_prevents_effects_after_one_accepted_model_call(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    lease_released,  # noqa: F811
    monkeypatch,
    isolate_tool_registry,
):
    from types import SimpleNamespace
    from uuid import UUID

    from agentflow_core.app.endpoints import shared
    from agentflow_core.database.connection import get_database
    from agentflow_core.database.migration_models import ToolModel
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.tool import Tool
    from tests.integration.test_manager_wait_runtime import _function_call

    client, agent_id, conversation_id = chat
    effects = []

    async def deliver(body: str):
        effects.append(body)
        return {"delivered": body}

    tool = Tool(
        name="write_sink_" + uuid4().hex[:8],
        description="Write to the local test sink",
        func=deliver,
        auth="service",
        supports_async=False,
        side_effects="once",
    )
    isolate_tool_registry()
    tool_registry.register_tool(tool)
    async with get_async_session() as session, session.begin():
        session.add(
            ToolModel(
                is_public=True,
                id=UUID(str(tool.id)),
                name=tool.name,
                description=tool.description,
                source="system",
                available=True,
                configuration={"auth": "service"},
            )
        )
    database = await get_database()
    await AgentCatalogStore(database).assign_tool_to_agent(agent_id, str(tool.id))
    await shared.get_agent_registry().invalidate_cache(agent_id)

    plain_provider = litellm_transport.litellm.aresponses

    async def provider(**kwargs):
        if fake_lab_provider:
            return await plain_provider(**kwargs)
        fake_lab_provider.append(kwargs)

        async def chunks():
            response = SimpleNamespace(
                id="resp_before_effect",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="About to deliver.")
            for event in _function_call(1, tool.name, {"body": "must not happen"}):
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    real_checkpoint = ExecutionService.checkpoint_assistant_message_state

    async def checkpoint(**kwargs):
        if kwargs.get("stream_state") == "completed" and kwargs.get("content") == "About to deliver.":
            raise RuntimeError("pre-tool transcript unavailable")
        return await real_checkpoint(**kwargs)

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    monkeypatch.setattr(ExecutionService, "checkpoint_assistant_message_state", checkpoint)
    message_id = str(uuid4())
    try:
        response = await client.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "Deliver the accepted body.",
                "message_id": message_id,
                "conversation_id": conversation_id,
                "selected_tools": [tool.name],
                "stream": True,
            },
        )
        assert response.status_code == 200
        assert effects == []
        assert [event["content"]["error_type"] for event in _events(response) if event["type"] == "error"] == [
            "RuntimeError"
        ]
        assert effects == [] and len(fake_lab_provider) == 1
        run = await _run_row(conversation_id, message_id)
        assert run.status == "failed"
        await asyncio.wait_for(lease_released.wait(), timeout=5)
        assert await _lease_owner(conversation_id) is None
        async with get_async_session() as session:
            charges = (
                await session.execute(
                    sa.text("SELECT success,total_cost_usd FROM llm_usage_events WHERE conversation_id=:id"),
                    {"id": conversation_id},
                )
            ).all()
            assert len(charges) == 1 and charges[0].success is True and charges[0].total_cost_usd > 0
        parts = await ConversationService.get_conversation_parts(conversation_id)
        assert not [part for part in parts if part.part_type == "tool_request"]
        segments = [part for part in parts if part.part_type == "agent_text"]
        assert len(segments) == 1 and segments[0].extra_metadata["stream_state"] == "failed_partial"
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(sa.delete(ToolModel).where(ToolModel.id == UUID(str(tool.id))))
