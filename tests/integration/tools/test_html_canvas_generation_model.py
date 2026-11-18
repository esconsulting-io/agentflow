"""The generation model and reasoning effort of ``create_html_canvas`` through ``Tool.run``.

Real PostgreSQL, Redis admission, tenant model policy and LLM service; only the provider SDK call is substituted.
The assertions read the provider request the tool sent, the call's END event, its usage row and its artifact.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import os
from typing import Any

import litellm
import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.base import ConversationPartData
from framework.database.connection import get_database, tenant_context
from framework.llm import litellm_service as llm
from framework.llm.model_registry import (
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    supports_json_schema_response_format,
)
from framework.llm.reasoning import ReasoningConfig, ReasoningNotSupportedError, resolve_reasoning
from framework.models.executable import Event, EventType
from framework.services.conversation_service import ConversationService
from framework.services.outbox_service import drain_outbox
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import chat_model_waterfall, get_tenant_llm_service
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.tools.test_html_canvas import _OWNER, _artifacts, _canvas_writer, _run
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database]

_DOCUMENT = "<!doctype html><html><head></head><body><main>Revenue $120,000</main></body></html>"


class _CanvasRuntime:
    def __init__(self, tenant: str, conversation_id: str, available: list[str]) -> None:
        self.tenant = tenant
        self.conversation_id = conversation_id
        # The tenant's strict-JSON-schema chat models in waterfall order; the first is the workspace default.
        self.available = available
        self.provider_requests: list[dict[str, Any]] = []

    async def run(self, arguments: dict[str, Any]) -> list[Event]:
        turn = (self.conversation_id, RealTestDataFactory.create_unique_id("msg"))
        events = await _run(self.tenant, turn, "create_html_canvas", arguments)
        await drain_background_tasks(timeout=30)
        return events


@pytest_asyncio.fixture
async def canvas(processing_tenant, funded_processing_tenant, monkeypatch) -> AsyncIterator[_CanvasRuntime]:
    """A bootstrapped, funded tenant with OpenAI and Anthropic platform keys and a scripted provider SDK."""
    from config import settings as config_settings
    from framework.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from framework.utils import redis_pool

    redis_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings, "REDIS_URL", redis_url)
    monkeypatch.setattr(llm, "REDIS_URL", redis_url)
    redis_pool.reset_shared_redis()
    await close_funder_runtime()
    await start_funder_runtime()
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    conversation = await ConversationService.create_conversation(
        title="canvas generation model", owner_user_id=_OWNER, agent_id=agent.id
    )
    policy = await get_tenant_llm_service().get_model_policy(processing_tenant)
    runtime = _CanvasRuntime(
        processing_tenant,
        conversation.id,
        chat_model_waterfall(policy, (), require_json_schema=True),
    )

    async def provider(**kwargs):
        runtime.provider_requests.append(kwargs)
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"title": "Revenue", "html": _DOCUMENT, "source_summary": ""}),
                    },
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )

    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm.LiteLLMService(enable_overhead_monitoring=False))
    monkeypatch.setattr(llm.litellm, "acompletion", provider)
    try:
        yield runtime
    finally:
        await drain_background_tasks(timeout=10)
        await llm.close_litellm_request_cache()
        await close_funder_runtime()
        await redis_pool.close_shared_redis()


def _terminal(events: list[Event], event_type: EventType) -> Event:
    (terminal,) = [event for event in events if event.type == event_type and event.parent_call_id is not None]
    return terminal


async def test_omitted_model_generates_on_the_workspace_default_and_reports_what_ran(canvas: _CanvasRuntime) -> None:
    """Fails when a call without ``model`` leaves the waterfall model or background effort, when the call's END
    event or usage row does not name the model that ran, or when the canvas is not stored."""
    default_model = canvas.available[0]

    events = await canvas.run({"brief": "Quarterly canvas"})

    (request,) = canvas.provider_requests
    assert (request["model"], request["reasoning_effort"]) == (default_model, "low")
    end = _terminal(events, EventType.END)
    assert end.content["models_used"] == [default_model]
    assert end.content["custom_metrics"]["primary_reasoning_effort"] == "low"
    (artifact,) = await _artifacts(canvas.tenant, canvas.conversation_id)
    assert (artifact.state["stream_status"], artifact.content["title"]) == ("complete", "Revenue")
    db = await get_database()
    await drain_outbox()
    async with db.async_session_factory() as session:
        usage = (
            await session.execute(
                sa.text("SELECT call_id, model_name, conversation_id FROM llm_usage_events WHERE call_id = :call_id"),
                {"call_id": end.call_id},
            )
        ).all()
    assert [tuple(row) for row in usage] == [(end.call_id, default_model, canvas.conversation_id)]


async def test_explicit_model_and_effort_run_exactly_as_requested(canvas: _CanvasRuntime) -> None:
    """Fails when an enabled explicit model or a supported explicit effort is replaced by another."""
    model = next(
        candidate
        for candidate in reversed(canvas.available)
        if get_model_spec(candidate).reasoning is not None
        and "high" in get_model_spec(candidate).reasoning.supported_efforts
    )
    assert model != canvas.available[0]

    events = await canvas.run({"brief": "Quarterly canvas", "model": model, "reasoning_effort": "high"})

    (request,) = canvas.provider_requests
    assert (request["model"], request["reasoning_effort"]) == (model, "high")
    end = _terminal(events, EventType.END)
    assert end.content["models_used"] == [model]
    assert end.content["custom_metrics"]["primary_reasoning_effort"] == "high"


async def test_unavailable_model_or_unsupported_effort_is_refused_without_a_substitute(canvas: _CanvasRuntime) -> None:
    """Fails when a model the tenant has not enabled, or an effort the model cannot run, reaches a provider, leaves
    an artifact behind, or is answered without the tenant's usable models; and when supplied HTML needs a model."""
    unavailable = next(
        model
        for model in get_supported_model_ids()
        if supports_json_schema_response_format(model)
        and get_model_provider(model, default=None) not in {"openai", "anthropic", "openrouter"}
    )

    refused = _terminal(await canvas.run({"brief": "Quarterly canvas", "model": unavailable}), EventType.ERROR)

    assert (refused.content["error_type"], refused.content["retryable"]) == ("VALIDATION_ERROR", False)
    assert refused.content["error_message"].startswith(f"model '{unavailable}' cannot generate this canvas: ")
    assert refused.content["error_message"].endswith(
        f"Omit model to use the workspace default, or choose one of: {', '.join(canvas.available)}."
    )

    model, effort = next(
        (candidate, effort)
        for candidate in canvas.available
        for effort in ("max", "xhigh", "minimal", "none")
        if _rejects(candidate, effort)
    )
    refused = _terminal(
        await canvas.run({"brief": "Quarterly canvas", "model": model, "reasoning_effort": effort}), EventType.ERROR
    )
    assert refused.content["error_type"] == "VALIDATION_ERROR"
    assert refused.content["error_message"].startswith(
        f"reasoning_effort '{effort}' cannot be used with model '{model}': "
    )
    assert canvas.provider_requests == []
    assert await _artifacts(canvas.tenant, canvas.conversation_id) == []

    saved = await canvas.run({"brief": "Saved canvas", "html": _DOCUMENT, "model": unavailable})
    assert [event for event in saved if event.type == EventType.ERROR] == []
    assert canvas.provider_requests == []
    assert len(await _artifacts(canvas.tenant, canvas.conversation_id)) == 1


def _rejects(model: str, effort: str) -> bool:
    try:
        resolve_reasoning(ReasoningConfig.from_legacy(effort), get_model_spec(model))
    except ReasoningNotSupportedError:
        return True
    return False


async def test_locked_model_runs_an_agent_dispatch_and_is_saved_on_the_tool_call(canvas: _CanvasRuntime) -> None:
    """Fails when the workspace's locked model does not generate an agent's canvas call, or when the saved tool
    call and its reloaded END event do not name the model and effort that ran."""
    from framework.agents.agent_factory import AgentFactory
    from framework.agents.tool_executor import ToolExecutor
    from framework.models.executable import ExecutionContext, reserve_owned_seq_block
    from framework.services.timeline_service import TimelineBuilder
    from framework.services.tool_service import ToolService

    db = await get_database()
    locked_model = canvas.available[-1]
    assert locked_model != canvas.available[0]
    tool = await ToolService.get_tool_by_name("create_html_canvas")
    assert tool is not None
    async with db.async_session_factory() as session:
        assert await ToolService.set_tool_locked_arguments(tool.id, {"model": locked_model}, session=session)
        await session.commit()
    message_id = RealTestDataFactory.create_unique_id("msg")
    # A reloaded timeline groups an assistant turn under the user message that opened it.
    await db.create_conversation_part(
        ConversationPartData(
            id=RealTestDataFactory.create_unique_id("user"),
            conversation_id=canvas.conversation_id,
            part_type="user",
            seq=await ConversationService.reserve_conversation_part_seq_block(canvas.conversation_id, 1),
            content="Make a canvas",
            started_at=utc_now_naive(),
        )
    )

    async with _canvas_writer(canvas.tenant, (canvas.conversation_id, message_id)) as (root_call_id, agent_id):
        agent = await AgentFactory.create_from_db(agent_id)
        initial_seq, seq_block_end = await reserve_owned_seq_block(canvas.conversation_id)
        context = ExecutionContext(
            call_id=root_call_id,
            root_call_id=root_call_id,
            conversation_id=canvas.conversation_id,
            message_id=message_id,
            user_id=_OWNER,
            stream=False,
            initial_seq=initial_seq,
            seq_block_end=seq_block_end,
        )
        executor = ToolExecutor(
            tool_manager=agent.tool_manager,
            memory_manager=agent.memory_manager,
            agent_name=agent.name,
            agent_id=agent._db_agent_id,
            expected_tool_fingerprints=agent._active_tool_policy_fingerprints,
        )
        call = {
            "id": RealTestDataFactory.create_unique_id("call"),
            "type": "function",
            "function": {"name": "create_html_canvas", "arguments": json.dumps({"brief": "Quarterly canvas"})},
        }
        async for _event in executor.execute(tool_calls=[call], context=context):
            pass
        await db.create_conversation_part(
            ConversationPartData(
                id=RealTestDataFactory.create_unique_id("answer"),
                conversation_id=canvas.conversation_id,
                part_type="agent_text",
                seq=context.next_seq(),
                call_id=root_call_id,
                root_call_id=root_call_id,
                content="Here is the canvas.",
                started_at=utc_now_naive(),
            )
        )
        await drain_background_tasks(timeout=30)
    async with tenant_context(canvas.tenant):
        await drain_outbox()
        parts = await ConversationService.get_conversation_parts(canvas.conversation_id, limit=None)

    (request,) = canvas.provider_requests
    assert request["model"] == locked_model
    (response,) = [part for part in parts if part.part_type == "tool_response"]
    assert response.extra_metadata["models_used"] == [locked_model]
    assert response.extra_metadata["primary_reasoning_effort"] == request["reasoning_effort"]
    (end,) = [
        event
        for message in TimelineBuilder(parts, []).build()
        for event in message.get("unifiedEvents", [])
        if event["type"] == "end" and event.get("call_name") == "create_html_canvas"
    ]
    assert end["content"]["models_used"] == [locked_model]
    assert end["content"]["custom_metrics"] == {"primary_reasoning_effort": request["reasoning_effort"]}
