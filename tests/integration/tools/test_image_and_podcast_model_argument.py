"""The ``model`` argument of ``generate_image`` and ``create_podcast_episode`` through a real agent's tool executor.

Real PostgreSQL, Redis admission, tenant model policy, tool catalog and workspace argument locks. Only the provider
calls are substituted: the image provider request (``generate_image_bytes``), the script model's SDK call, and the
podcast's speech synthesis and audio stitching. The assertions read the model each provider request named, the call's
live START input, the saved tool rows and their reloaded timeline, the agent-facing schema and the tool catalog.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import json
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import litellm
import pytest
import pytest_asyncio

from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.base import ConversationPartData
from framework.database.connection import get_database, tenant_context
from framework.llm import litellm_service as llm
from framework.models.executable import Event, EventType
from framework.services import image_generation_service as images
from framework.services.conversation_service import ConversationService
from framework.services.outbox_service import drain_outbox
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import chat_model_waterfall, get_tenant_llm_service
from framework.services.tool_service import ToolService
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.tools.test_html_canvas import _OWNER, _artifacts, _canvas_writer
from tests.utils.real_data_factory import RealTestDataFactory
from tools.internal import generate_image as image_tool, podcast_episode as podcast_tool

pytestmark = [pytest.mark.integration, pytest.mark.database]

_GEMINI_IMAGE = "gemini/gemini-3.1-flash-image"
_OPENAI_IMAGE = "openai/gpt-image-1.5"
_IMAGE_ARGUMENTS = {"prompt": "a lighthouse at dusk", "title": "Lighthouse"}
_PODCAST_ARGUMENTS = {"brief": "Renewal recap"}
_SCRIPT = {
    "title": "Renewal Briefing",
    "description": "A quick account recap.",
    "source_summary": "Built from account notes.",
    "hosts": ["Maya", "Noah"],
    "script": [
        {"speaker": "A", "text": "Here is the setup."},
        {"speaker": "B", "text": "Here is the next move."},
    ],
    "ai_disclosure": "AI-generated audio.",
}


@dataclass
class _Workspace:
    tenant: str
    conversation_id: str
    # The tenant's strict-JSON-schema chat models in waterfall order; the first is the workspace default.
    chat_models: list[str]
    image_requests: list[str] = field(default_factory=list)
    script_requests: list[str] = field(default_factory=list)


@dataclass
class _Dispatched:
    events: list[Event]
    live_input: dict[str, Any] | None
    parts: list[Any]

    def error(self) -> dict[str, Any]:
        (error,) = [event.content for event in self.events if event.type == EventType.ERROR]
        return error

    def shown_input(self) -> dict[str, Any]:
        """The input of the conversation's latest tool call (this one) as the reloaded timeline shows it."""
        from framework.services.timeline_service import TimelineBuilder

        *_earlier, start = [
            event
            for message in TimelineBuilder(self.parts, []).build()
            for event in message.get("unifiedEvents", [])
            if event["type"] == "start" and event.get("call_name") in {"generate_image", "create_podcast_episode"}
        ]
        return start["content"]["input"]

    def requested_input(self) -> dict[str, Any]:
        *_earlier, requested = [part for part in self.parts if part.part_type == "tool_request"]
        return requested.input_data


@pytest_asyncio.fixture
async def workspace(processing_tenant, funded_processing_tenant, monkeypatch) -> AsyncIterator[_Workspace]:
    """A bootstrapped, funded tenant whose MainAgent has both tools, with OpenAI, Anthropic and Gemini platform keys,
    both image models enabled and the Gemini image model as the workspace default image model."""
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
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY")
    db = await get_database()
    await bootstrap_tenant(db)
    service = get_tenant_llm_service()
    policy = await service.get_model_policy(processing_tenant)
    await service.set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models | {_GEMINI_IMAGE, _OPENAI_IMAGE}),
        updated_by="admin",
    )
    await service.set_default_image_generation_model(processing_tenant, _GEMINI_IMAGE, updated_by="admin")
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    image_row = await ToolService.get_tool_by_name("generate_image")
    assert image_row is not None
    assert await db.assign_tool_to_agent(agent.id, image_row.id)
    conversation = await ConversationService.create_conversation(
        title="model argument", owner_user_id=_OWNER, agent_id=agent.id
    )
    runtime = _Workspace(
        processing_tenant,
        conversation.id,
        chat_model_waterfall(await service.get_model_policy(processing_tenant), (), require_json_schema=True),
    )

    async def image_provider(**kwargs: Any) -> images.GeneratedImage:
        runtime.image_requests.append(kwargs["model"])
        return images.GeneratedImage(b"generated-media", "image/png", "png", 1024, 1024, kwargs["model"])

    async def script_provider(**kwargs: Any) -> litellm.ModelResponse:
        runtime.script_requests.append(kwargs["model"])
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(_SCRIPT)}}
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )

    storage = SimpleNamespace(upload_file=AsyncMock(return_value="attachments/test-output"), delete_file=AsyncMock())
    monkeypatch.setattr("framework.attachments.ingestion.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr(image_tool, "generate_image_bytes", image_provider)
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm.LiteLLMService(enable_overhead_monitoring=False))
    monkeypatch.setattr(llm.litellm, "acompletion", script_provider)
    monkeypatch.setattr(podcast_tool, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(podcast_tool, "_resolve_xai_tts_execution_plan", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(podcast_tool, "_synthesize_segments", AsyncMock(return_value=[b"segment"]))
    monkeypatch.setattr(podcast_tool, "_stitch_mp3_segments", lambda _chunks: (b"episode-audio", 120.0))
    monkeypatch.setattr(
        podcast_tool,
        "ingest_bytes",
        AsyncMock(
            return_value={"file_id": "file-episode", "name": "episode.mp3", "content_type": "audio/mpeg", "size": 13}
        ),
    )
    try:
        yield runtime
    finally:
        await drain_background_tasks(timeout=10)
        await llm.close_litellm_request_cache()
        await close_funder_runtime()
        await redis_pool.close_shared_redis()


async def _dispatch(workspace: _Workspace, tool_name: str, arguments: dict[str, Any]) -> _Dispatched:
    """Run one call of ``tool_name`` through MainAgent's tool executor on a verbose stream, as a model's call runs."""
    from framework.agents.agent_factory import AgentFactory
    from framework.agents.tool_executor import ToolExecutor
    from framework.models.executable import ExecutionContext, reserve_owned_seq_block

    db = await get_database()
    message_id = RealTestDataFactory.create_unique_id("msg")
    # A reloaded timeline groups an assistant turn under the user message that opened it.
    await db.create_conversation_part(
        ConversationPartData(
            id=RealTestDataFactory.create_unique_id("user"),
            conversation_id=workspace.conversation_id,
            part_type="user",
            seq=await ConversationService.reserve_conversation_part_seq_block(workspace.conversation_id, 1),
            content="Make it",
            started_at=utc_now_naive(),
        )
    )
    call_id = RealTestDataFactory.create_unique_id("call")
    events: list[Event] = []
    async with _canvas_writer(workspace.tenant, (workspace.conversation_id, message_id)) as (root_call_id, agent_id):
        agent = await AgentFactory.create_from_db(agent_id)
        initial_seq, seq_block_end = await reserve_owned_seq_block(workspace.conversation_id)
        context = ExecutionContext(
            call_id=root_call_id,
            root_call_id=root_call_id,
            conversation_id=workspace.conversation_id,
            message_id=message_id,
            user_id=_OWNER,
            stream=False,
            verbose=True,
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
        call = {"id": call_id, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}
        async for event in executor.execute(tool_calls=[call], context=context):
            if event.call_id == call_id:
                events.append(event)
        await db.create_conversation_part(
            ConversationPartData(
                id=RealTestDataFactory.create_unique_id("answer"),
                conversation_id=workspace.conversation_id,
                part_type="agent_text",
                seq=context.next_seq(),
                call_id=root_call_id,
                root_call_id=root_call_id,
                content="Done.",
                started_at=utc_now_naive(),
            )
        )
        await drain_background_tasks(timeout=30)
    async with tenant_context(workspace.tenant):
        await drain_outbox()
        parts = await ConversationService.get_conversation_parts(workspace.conversation_id, limit=None)
    starts = [json.loads(event.content["input"]) for event in events if event.type == EventType.START]
    return _Dispatched(events, starts[0] if starts else None, parts)


async def _agent_schema(tool_name: str) -> dict[str, Any]:
    """The parameters schema MainAgent offers its model for ``tool_name``."""
    from framework.agents.agent_factory import AgentFactory

    agent_row = await (await get_database()).get_agent_by_name("MainAgent")
    assert agent_row is not None
    agent = await AgentFactory.create_from_db(agent_row.id)
    (definition,) = [tool for tool in agent.tool_manager.get_openai_tools() if tool["function"]["name"] == tool_name]
    return definition["function"]["parameters"]


async def _lock(tool_name: str, arguments: dict[str, Any]) -> None:
    tool = await ToolService.get_tool_by_name(tool_name)
    assert tool is not None
    async with (await get_database()).async_session_factory() as session:
        assert await ToolService.set_tool_argument_settings(
            tool.id, locked_arguments=arguments, bound_arguments={}, session=session
        )
        await session.commit()


async def _catalog_model_argument(workspace: _Workspace, tool_name: str) -> dict[str, Any]:
    """The ``model`` entry of the tool's ``lockable_arguments`` as a tool admin reads the catalog."""
    from fastapi import FastAPI
    import httpx

    from app.endpoints import tools as tools_endpoint
    from app.middleware.auth0_middleware import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    app = FastAPI()
    app.include_router(tools_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        tenant_name=workspace.tenant,
        principal_type="user",
        token_scopes=[],
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        listed = await client.get("/api/v1/tools", params={"name": tool_name})
    assert listed.status_code == 200, listed.text
    (entry,) = [entry for entry in listed.json()[0]["lockable_arguments"] if entry["name"] == "model"]
    return entry


async def test_image_model_omitted_runs_the_workspace_default_and_a_chosen_model_runs_as_chosen(
    workspace: _Workspace,
) -> None:
    """Fails when an image call without ``model`` runs another model than the workspace default image model, when
    its Input does not show that model while the replayed call keeps only what the agent sent, when the catalog
    reports another default or other options than the workspace's image models, or when a chosen image model is
    replaced."""
    catalog_entry = await _catalog_model_argument(workspace, "generate_image")

    omitted = await _dispatch(workspace, "generate_image", _IMAGE_ARGUMENTS)
    chosen = await _dispatch(workspace, "generate_image", {**_IMAGE_ARGUMENTS, "model": _OPENAI_IMAGE})

    assert workspace.image_requests == [_GEMINI_IMAGE, _OPENAI_IMAGE]
    assert omitted.live_input == omitted.shown_input() == {**_IMAGE_ARGUMENTS, "model": _GEMINI_IMAGE}
    assert omitted.requested_input() == _IMAGE_ARGUMENTS
    assert chosen.live_input == {**_IMAGE_ARGUMENTS, "model": _OPENAI_IMAGE}
    assert catalog_entry == {
        "name": "model",
        "kind": "enum",
        "options": [_GEMINI_IMAGE, _OPENAI_IMAGE],
        "nullable": True,
        "resolved_default": _GEMINI_IMAGE,
    }
    generated = await _artifacts(workspace.tenant, workspace.conversation_id)
    assert sorted(artifact.content["model"] for artifact in generated) == sorted([_GEMINI_IMAGE, _OPENAI_IMAGE])


async def test_image_model_the_workspace_cannot_run_is_refused_without_a_substitute(workspace: _Workspace) -> None:
    """Fails when a disabled image model or a chat model reaches the image provider, leaves an artifact behind, or is
    refused without the reason and the image models the workspace can run."""
    service = get_tenant_llm_service()
    await service.set_default_image_generation_model(workspace.tenant, _OPENAI_IMAGE, updated_by="admin")
    policy = await service.get_model_policy(workspace.tenant)
    await service.set_model_availability(
        workspace.tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models - {_GEMINI_IMAGE}),
        updated_by="admin",
    )

    disabled = await _dispatch(workspace, "generate_image", {**_IMAGE_ARGUMENTS, "model": _GEMINI_IMAGE})
    chat_model = await _dispatch(workspace, "generate_image", {**_IMAGE_ARGUMENTS, "model": workspace.chat_models[0]})

    assert (disabled.error()["error_type"], disabled.error()["retryable"]) == ("VALIDATION_ERROR", False)
    assert disabled.error()["error_message"] == (
        f"model '{_GEMINI_IMAGE}' cannot generate this image: Image model '{_GEMINI_IMAGE}' is disabled or not "
        f"allowed for this tenant. Available image models: {_OPENAI_IMAGE}. Omit model to use the workspace default."
    )
    assert "does not support image generation" in chat_model.error()["error_message"]
    assert workspace.image_requests == []
    assert await _artifacts(workspace.tenant, workspace.conversation_id) == []


async def test_locked_image_model_is_hidden_refused_when_supplied_and_runs_every_call(workspace: _Workspace) -> None:
    """Fails when a workspace-locked image model is offered to the agent, accepted from it, or not the model the call
    runs and shows in its Input."""
    await _lock("generate_image", {"model": _OPENAI_IMAGE})

    schema = await _agent_schema("generate_image")
    supplied = await _dispatch(workspace, "generate_image", {**_IMAGE_ARGUMENTS, "model": _GEMINI_IMAGE})
    locked = await _dispatch(workspace, "generate_image", _IMAGE_ARGUMENTS)

    assert "model" not in schema["properties"]
    assert supplied.error()["error_message"] == (
        "Tool 'generate_image' does not accept 'model': a workspace admin fixed this argument. "
        "Call the tool again without it."
    )
    assert workspace.image_requests == [_OPENAI_IMAGE]
    assert locked.live_input == locked.shown_input() == {**_IMAGE_ARGUMENTS, "model": _OPENAI_IMAGE}
    assert locked.requested_input() == _IMAGE_ARGUMENTS


async def test_podcast_script_model_omitted_runs_the_workspace_default_and_a_chosen_model_runs_as_chosen(
    workspace: _Workspace,
) -> None:
    """Fails when a podcast without ``model`` writes its script on another model than the workspace default chat
    model, when its Input does not show that model while the replayed call keeps only what the agent sent, when the
    catalog reports another default, or when a chosen script model is replaced."""
    default_model, chosen_model = workspace.chat_models[0], workspace.chat_models[-1]
    assert default_model != chosen_model
    catalog_entry = await _catalog_model_argument(workspace, "create_podcast_episode")

    omitted = await _dispatch(workspace, "create_podcast_episode", _PODCAST_ARGUMENTS)
    chosen = await _dispatch(workspace, "create_podcast_episode", {**_PODCAST_ARGUMENTS, "model": chosen_model})

    assert workspace.script_requests == [default_model, chosen_model]
    assert omitted.live_input == omitted.shown_input() == {**_PODCAST_ARGUMENTS, "model": default_model}
    assert omitted.requested_input() == _PODCAST_ARGUMENTS
    assert chosen.live_input == {**_PODCAST_ARGUMENTS, "model": chosen_model}
    assert catalog_entry == {
        "name": "model",
        "kind": "chat_model",
        "options": None,
        "nullable": True,
        "resolved_default": default_model,
    }
    episodes = await _artifacts(workspace.tenant, workspace.conversation_id)
    assert sorted(episode.content["script_model"] for episode in episodes) == sorted([default_model, chosen_model])
    assert {episode.state["stream_status"] for episode in episodes} == {"complete"}


async def test_podcast_script_model_the_workspace_cannot_run_is_refused_without_a_substitute(
    workspace: _Workspace,
) -> None:
    """Fails when a script model the tenant has not enabled reaches a provider, leaves an episode artifact behind, or
    is refused without the chat models the workspace can run."""
    from framework.llm.model_registry import (
        get_model_provider,
        get_supported_model_ids,
        supports_json_schema_response_format,
    )

    unavailable = next(
        model
        for model in get_supported_model_ids()
        if supports_json_schema_response_format(model)
        and get_model_provider(model, default=None) not in {"openai", "anthropic", "openrouter", "google", "gemini"}
    )

    refused = await _dispatch(workspace, "create_podcast_episode", {**_PODCAST_ARGUMENTS, "model": unavailable})
    image_model = await _dispatch(workspace, "create_podcast_episode", {**_PODCAST_ARGUMENTS, "model": _OPENAI_IMAGE})

    assert (refused.error()["error_type"], refused.error()["retryable"]) == ("VALIDATION_ERROR", False)
    assert refused.error()["error_message"].startswith(f"model '{unavailable}' cannot write this podcast script: ")
    assert refused.error()["error_message"].endswith(
        f"Omit model to use the workspace default, or choose one of: {', '.join(workspace.chat_models)}."
    )
    assert "must support strict JSON Schema responses" in image_model.error()["error_message"]
    assert workspace.script_requests == []
    assert await _artifacts(workspace.tenant, workspace.conversation_id) == []


async def test_locked_podcast_script_model_is_hidden_refused_when_supplied_and_runs_every_call(
    workspace: _Workspace,
) -> None:
    """Fails when a workspace-locked script model is offered to the agent, accepted from it, or not the model the
    script is written on and the call shows in its Input."""
    locked_model = workspace.chat_models[-1]
    await _lock("create_podcast_episode", {"model": locked_model})

    schema = await _agent_schema("create_podcast_episode")
    supplied = await _dispatch(
        workspace, "create_podcast_episode", {**_PODCAST_ARGUMENTS, "model": workspace.chat_models[0]}
    )
    locked = await _dispatch(workspace, "create_podcast_episode", _PODCAST_ARGUMENTS)

    assert "model" not in schema["properties"]
    assert supplied.error()["error_message"] == (
        "Tool 'create_podcast_episode' does not accept 'model': a workspace admin fixed this argument. "
        "Call the tool again without it."
    )
    assert workspace.script_requests == [locked_model]
    assert locked.live_input == locked.shown_input() == {**_PODCAST_ARGUMENTS, "model": locked_model}
    assert locked.requested_input() == _PODCAST_ARGUMENTS


async def _disable(workspace: _Workspace, model: str) -> None:
    service = get_tenant_llm_service()
    policy = await service.get_model_policy(workspace.tenant)
    await service.set_model_availability(
        workspace.tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models - {model}),
        updated_by="admin",
    )


async def test_locked_image_model_that_became_unavailable_is_reported_to_the_admin(workspace: _Workspace) -> None:
    """Fails when a locked image model the workspace no longer enables reaches the provider, or the refusal tells the
    agent to omit an argument it cannot send instead of telling it a workspace admin must update the lock."""
    await _lock("generate_image", {"model": _OPENAI_IMAGE})
    await _disable(workspace, _OPENAI_IMAGE)

    refused = await _dispatch(workspace, "generate_image", _IMAGE_ARGUMENTS)

    assert (refused.error()["error_type"], refused.error()["retryable"]) == ("VALIDATION_ERROR", False)
    assert refused.error()["error_message"] == (
        f"The model '{_OPENAI_IMAGE}' a workspace admin fixed for tool 'generate_image' is unavailable and cannot "
        f"generate this image: Image model '{_OPENAI_IMAGE}' is disabled or not allowed for this tenant. Available "
        f"image models: {_GEMINI_IMAGE}. A workspace admin needs to update this tool's lock on 'model'."
    )
    assert workspace.image_requests == []


@pytest.mark.parametrize(
    ("tool_name", "arguments", "purpose"),
    [
        ("create_podcast_episode", _PODCAST_ARGUMENTS, "write this podcast script"),
        ("create_html_canvas", {"brief": "Quarterly canvas"}, "generate this canvas"),
    ],
)
async def test_locked_chat_model_that_became_unavailable_is_reported_to_the_admin(
    workspace: _Workspace, tool_name: str, arguments: dict[str, Any], purpose: str
) -> None:
    """Fails when a locked chat model the workspace no longer enables reaches a provider, or the refusal tells the
    agent to omit an argument it cannot send instead of telling it a workspace admin must update the lock."""
    locked_model = workspace.chat_models[-1]
    await _lock(tool_name, {"model": locked_model})
    await _disable(workspace, locked_model)

    refused = await _dispatch(workspace, tool_name, arguments)

    message = refused.error()["error_message"]
    assert message.startswith(
        f"The model '{locked_model}' a workspace admin fixed for tool '{tool_name}' is unavailable and cannot "
        f"{purpose}: "
    )
    assert message.endswith(" A workspace admin needs to update this tool's lock on 'model'.")
    assert "Omit model" not in message
    assert workspace.script_requests == []


async def test_byo_key_workspace_without_a_usable_image_key_still_lists_its_tools(
    processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a workspace on its own provider keys, with an image model enabled but no usable key for it, cannot
    load its tools list, the catalog offers other image models than the ones its settings enable, or the catalog
    reports a default image model while the workspace has none."""
    import uuid

    import sqlalchemy as sa

    from framework.database.migration_models import LLMConfigurationModel
    from framework.services.tenant_llm_service import TenantLLMService

    def undecryptable(_value: str) -> str:
        raise ValueError("key material does not decrypt")

    monkeypatch.setattr(TenantLLMService, "_get_encryption", lambda _self: SimpleNamespace(decrypt=undecryptable))
    db = await get_database()
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        session.add(
            LLMConfigurationModel(
                uuid=str(uuid.uuid4()),
                provider="openai",
                encrypted_api_key="stored-but-unusable",
                key_source="tenant",
                created_by_user_id="admin",
                updated_by_user_id="admin",
                pricing_authorization="standard_list",
                allowed_models=[_OPENAI_IMAGE],
            )
        )
        await session.execute(sa.text("UPDATE tenant_config SET llm_key_mode = 'byo'"))
        await session.commit()
    policy = await get_tenant_llm_service().get_model_policy(processing_tenant)
    assert policy.mode == "byo"
    assert policy.is_model_enabled(_OPENAI_IMAGE)

    entry = await _catalog_model_argument(
        _Workspace(processing_tenant, conversation_id="", chat_models=[]), "generate_image"
    )

    assert entry == {
        "name": "model",
        "kind": "enum",
        "options": [_OPENAI_IMAGE],
        "nullable": True,
        "resolved_default": None,
    }


async def test_image_call_without_a_workspace_default_image_model_is_refused_without_a_substitute(
    workspace: _Workspace,
) -> None:
    """Fails when an image call without ``model`` in a workspace with no default image model reaches the image
    provider on any model, leaves an artifact behind, is refused without telling the agent an admin must choose the
    default, or when the config API and the tool catalog report a default image model the workspace does not have."""
    from tests.integration.tools.test_model_council_models import _llm_config_client

    await get_tenant_llm_service().set_default_image_generation_model(workspace.tenant, None, updated_by="admin")

    refused = await _dispatch(workspace, "generate_image", _IMAGE_ARGUMENTS)
    async with _llm_config_client(workspace.tenant) as client:
        config = (await client.get("/api/v1/llm/config")).json()
    catalog_entry = await _catalog_model_argument(workspace, "generate_image")

    assert refused.error()["error_message"] == (
        "No default image model is set for this workspace. A workspace admin must choose one in LLM settings."
    )
    assert refused.live_input == _IMAGE_ARGUMENTS
    assert workspace.image_requests == []
    assert await _artifacts(workspace.tenant, workspace.conversation_id) == []
    assert (config["default_image_generation_model"], config["resolved_image_generation_model"]) == (None, None)
    assert catalog_entry["resolved_default"] is None


async def test_disabling_the_workspace_default_image_model_is_refused_like_an_agent_selected_model(
    workspace: _Workspace,
) -> None:
    """Fails when model availability can be updated to disable the workspace default image model, when the refusal is
    not the agent-reference conflict (409 ``model_access_referenced``, same shape) naming
    default_image_generation_model and the model, or when the refused update is saved anyway."""
    from tests.integration.tools.test_model_council_models import _llm_config_client

    async with _llm_config_client(workspace.tenant) as client:
        before = (await client.get("/api/v1/llm/config")).json()
        refused = await client.put(
            "/api/v1/llm/config/availability",
            json={
                "disabled_providers": [],
                "enabled_models": [model for model in before["enabled_models"] if model != _GEMINI_IMAGE],
            },
        )
        after = (await client.get("/api/v1/llm/config")).json()

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "code": "model_access_referenced",
        "message": (
            "Cannot remove model access to the workspace default image model (default_image_generation_model): "
            f"{_GEMINI_IMAGE}. Choose a different default image model first."
        ),
        "agent_ids": [],
        "agents": [],
        "model_ids": [_GEMINI_IMAGE],
    }
    assert (after["enabled_models"], after["default_image_generation_model"]) == (
        before["enabled_models"],
        _GEMINI_IMAGE,
    )
