"""Image dispatch crosses real budget admission and durable provider settlement."""

import base64
from decimal import Decimal
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import httpx
from PIL import Image
import pytest
import sqlalchemy as sa

from agentflow_core.budget import funder_runtime
from agentflow_core.config.settings import settings
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.tools import image_generation_service as images
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("provider_name", ["openai", "gemini"])
async def test_image_spend_is_admitted_and_settled_with_real_financial_evidence(monkeypatch, provider_name):
    """Provider usage and reasoning survive settlement, not just the monetary total."""
    png = io.BytesIO()
    Image.new("RGB", (1024, 1024)).save(png, format="PNG")
    dispatches = []
    if provider_name == "openai":
        model = "openai/gpt-image-2.6-flare"
        provider_usage = {
            "input_tokens": 10,
            "output_tokens": 1449,
            "total_tokens": 1459,
            "input_tokens_details": {"text_tokens": 10, "image_tokens": 0},
        }
        payload = {"data": [{"b64_json": base64.b64encode(png.getvalue()).decode()}], "usage": provider_usage}
        expected_cost, expected_output, expected_reasoning = Decimal("0.043520"), 1449, 0
    else:
        model = "gemini/gemini-3.1-flash-image"
        provider_usage = {
            "promptTokenCount": 10,
            "candidatesTokenCount": 1120,
            "thoughtsTokenCount": 8,
            "totalTokenCount": 1138,
            "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1120}],
        }
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png.getvalue()).decode()}}
                        ]
                    }
                }
            ],
            "usageMetadata": provider_usage,
        }
        expected_cost, expected_output, expected_reasoning = Decimal("0.067229"), 1128, 8

    async def provider(request):
        async with sessions() as session:
            phase = await session.scalar(
                sa.text("SELECT phase FROM provider_attempt_evidence WHERE usage_event_key=:key"), {"key": key}
            )
            assert phase == "dispatchable", "Provider traffic requires a committed dispatch checkpoint"
        dispatches.append(request)
        return httpx.Response(200, json=payload)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        images, "create_http_client", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(provider))
    )
    monkeypatch.setattr(
        images,
        "resolve_tenant_litellm_credentials",
        AsyncMock(
            return_value=SimpleNamespace(
                params={"api_key": "test-only"},
                billing_scope_id="local-development",
                credential_version_id="local-development",
            )
        ),
    )
    async with recovery_stack(monkeypatch) as (sessions, _, context, _, authority):
        monkeypatch.setattr(settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        key = "image:" + uuid.uuid4().hex
        result = await images.generate_image(
            model=model,
            options=images.ImageGenerationOptions(),
            prompt="a raccoon",
            tenant_id="budget-disposable",
            principal_user_id="test-user",
            usage_context=LLMUsageContext(agent_name="ExampleAgent", budget_context=context),
            usage_event_key=key,
        )
        assert result.data == png.getvalue()
        assert len(dispatches) == 1
        async with sessions() as session:
            attempt = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT phase, model_name, reserved_ceiling_usd FROM provider_attempt_evidence "
                            "WHERE usage_event_key=:key"
                        ),
                        {"key": key},
                    )
                )
                .mappings()
                .one()
            )
            assert attempt["phase"] == "settled"
            assert attempt["model_name"] == model
            if provider_name == "openai":
                assert attempt["reserved_ceiling_usd"] == Decimal("0.043515")
            usage = (
                await session.execute(
                    sa.text(
                        "SELECT t.payload FROM provider_attempt_transitions t "
                        "JOIN provider_attempt_evidence a USING(attempt_id) "
                        "WHERE t.phase='settled' AND a.usage_event_key=:key"
                    ),
                    {"key": key},
                )
            ).scalar_one()
            assert Decimal(usage["total_cost_usd"]) == expected_cost
            assert usage["input_tokens"] == 10
            assert usage["output_tokens"] == expected_output
            assert usage["reasoning_tokens"] == expected_reasoning
            assert usage["metadata"]["provider_usage"] == provider_usage


async def test_any_agent_can_generate_a_normal_image_artifact_and_attachment(processing_tenant, monkeypatch):
    from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.artifacts.defaults import load_artifact_defaults
    from agentflow_core.attachments import get_attachment_metadata
    from agentflow_core.bootstrap.resource_catalog import sync_resource_defaults
    from agentflow_core.bundled.tools.internal import generate_image as image_tool
    from agentflow_core.database.connection import get_async_session, get_database
    from agentflow_core.database.migration_models import Agent, Conversation, PersistenceOutbox
    from agentflow_core.models.executable import EventType
    from agentflow_core.slack.turn_handler import SlackAgentTurnHandler
    from agentflow_core.tools.runtime_context import build_tool_runtime_context
    from tests.fixtures.principals import canonical_test_user_id

    db = await get_database()
    defaults = [item for item in load_artifact_defaults() if item.name == "generated_image"]
    assert len(defaults) == 1
    await sync_resource_defaults(db, [], defaults, {})
    agent_id, conversation_id = str(uuid.uuid4()), str(uuid.uuid4())
    user_id = canonical_test_user_id("image-author")
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="Ordinary configured agent"))
        await session.commit()
        session.add(Conversation(id=conversation_id, origin_type="user_chat", agent_id=agent_id, owner_user_id=user_id))
        await session.commit()
    provider = AsyncMock(
        return_value=images.GeneratedImage(
            b"generated-media", "image/png", "png", 1024, 1024, "openai/gpt-image-2.6-flare"
        )
    )
    monkeypatch.setattr(
        image_tool, "resolve_image_generation_model", AsyncMock(return_value="openai/gpt-image-2.6-flare")
    )
    storage = SimpleNamespace(
        upload_file=AsyncMock(return_value="attachments/test-output.png"), delete_file=AsyncMock()
    )
    monkeypatch.setattr(image_tool, "generate_image_bytes", provider)
    monkeypatch.setattr("agentflow_core.attachments.ingestion.get_s3_service", lambda _tenant: storage)
    events = [
        event
        async for event in image_tool.generate_image.get().run(
            input={"prompt": "a mountain at sunrise", "title": "Sunrise"},
            runtime=build_tool_runtime_context(
                call_id="image-tool-" + uuid.uuid4().hex,
                conversation_id=conversation_id,
                message_id="image-user-part",
                agent_id=agent_id,
                tenant_id=processing_tenant,
                user_id=user_id,
            ),
        )
    ]
    assert events[-1].type is EventType.END, events[-1].content
    result = events[-1].content["result"]
    artifact = await ArtifactService.get_artifact(result["artifact_ids"][0])
    assert artifact.conversation_id == conversation_id
    assert artifact.artifact_type == "generated_image"
    assert artifact.state["stream_status"] == "complete"
    assert artifact.content == {
        "title": "Sunrise",
        "image_file_id": result["image_file_id"],
        "filename": "generated-image.png",
        "content_type": "image/png",
        "width": 1024,
        "height": 1024,
        "model": "openai/gpt-image-2.6-flare",
    }
    attachment = await get_attachment_metadata(result["image_file_id"], tenant=processing_tenant)
    assert attachment["conversation_id"] == conversation_id
    assert attachment["agent_id"] == agent_id
    assert attachment["uploaded_by_user_id"] == user_id
    handler = SlackAgentTurnHandler(
        tenant_id=processing_tenant, slack_client=None, runtime_factory=AgentFlowChannelRuntimeService
    )
    deliver = handler._artifact_delivery_callback(
        SimpleNamespace(team_id="TIMAGE", channel_id="CIMAGE", thread_ts=None, user_id="UIMAGE"),
        SimpleNamespace(principal_user_id=user_id),
        SimpleNamespace(last_conversation_id=conversation_id),
    )
    marker = (
        f'<artifact-marker type="generated_image" id="{artifact.id}" '
        'stream_status="complete" has_renderable_payload="true" />'
    )
    delivery_match = sa.and_(
        PersistenceOutbox.handler == "slack_upload_file",
        PersistenceOutbox.payload["conversation_id"].astext == conversation_id,
    )
    try:
        assert await deliver(f"**Before**\n{marker}\nAfter", None) is True
        async with get_async_session() as session:
            payload = (await session.execute(sa.select(PersistenceOutbox.payload).where(delivery_match))).scalar_one()
        assert payload["parts"] == [
            {"kind": "text", "value": "**Before**\n"},
            {"kind": "file", "value": result["image_file_id"]},
            {"kind": "text", "value": "\nAfter"},
        ]
        assert payload["file_ids"] == [result["image_file_id"]]
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(PersistenceOutbox).where(delivery_match))
            await session.commit()
    assert provider.call_args.kwargs["usage_context"].agent_id == agent_id
    assert provider.call_args.kwargs["principal_user_id"] == user_id
    provider.assert_awaited_once()
    storage.upload_file.assert_awaited_once()


async def test_image_model_runs_only_the_workspace_default(processing_tenant, monkeypatch):
    """Fails when an image call without a model runs on any model while the workspace has no default image model,
    runs on another model than the default, substitutes another model for an unavailable default, or when the
    workspace default image model can be made unavailable through model availability."""
    from agentflow_core.database.connection import get_async_session
    from agentflow_core.database.migration_models import Agent
    from agentflow_core.tenant_models.model_settings import ModelAccessReferenced
    from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

    service = TenantLLMService()
    # A chat model stays enabled alongside the image models.
    agent_model = "openai/gpt-5.4"
    keys = {"google": "google-test-only"}
    monkeypatch.setattr(service, "_get_platform_api_key", AsyncMock(side_effect=lambda provider: keys.get(provider)))
    monkeypatch.setattr(images, "get_tenant_llm_service", lambda: service)
    agent_id = str(uuid.uuid4())
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "INSERT INTO tenant_config (id) VALUES ('00000000-0000-0000-0000-000000000001') ON CONFLICT DO NOTHING"
            )
        )
        session.add(Agent(id=agent_id, name="Image-capable ordinary agent"))
        # The default council models must stay enabled, so they list only chat models this tenant keeps enabled.
        await session.execute(
            sa.text(
                "UPDATE tenant_config SET default_council_models = CAST(:models AS jsonb), "
                "default_image_generation_model = NULL"
            ),
            {"models": json.dumps([agent_model, "gemini/gemini-3.8-flash"])},
        )
        await session.commit()
    # Enable image models through the same tenant settings mutation used by the UI.
    await service.set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=[
            agent_model,
            "gemini/gemini-3.8-flash",
            "gemini/gemini-3.1-flash-image",
            "openai/gpt-image-2.6-flare",
        ],
        updated_by="admin",
    )
    no_default = "No default image model is set for this workspace. A workspace admin must choose one in LLM settings."
    with pytest.raises(images.ImageGenerationError) as refused:
        await images.resolve_image_generation_model(processing_tenant, None)
    assert str(refused.value) == no_default
    with pytest.raises(ValueError, match="'openai/gpt-image-2.6-flare' is not available in this tenant"):
        await service.set_default_image_generation_model(
            processing_tenant, "openai/gpt-image-2.6-flare", updated_by="admin"
        )
    keys["openai"] = "openai-test-only"
    await service.set_default_image_generation_model(
        processing_tenant, "gemini/gemini-3.1-flash-image", updated_by="admin"
    )
    assert await images.resolve_image_generation_model(processing_tenant, None) == "gemini/gemini-3.1-flash-image"
    await service.set_default_image_generation_model(
        processing_tenant, "openai/gpt-image-2.6-flare", updated_by="admin"
    )
    assert await images.resolve_image_generation_model(processing_tenant, None) == "openai/gpt-image-2.6-flare"
    # An unavailable default is named in the refusal, never replaced by another available image model.
    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE tenant_config SET llm_disabled_providers='[\"openai\"]'::jsonb"))
        await session.commit()
    with pytest.raises(images.ImageGenerationError) as unavailable:
        await images.resolve_image_generation_model(processing_tenant, None)
    assert str(unavailable.value) == (
        "Image model 'openai/gpt-image-2.6-flare' is disabled or not allowed for this tenant. "
        "Available image models: gemini/gemini-3.1-flash-image."
    )
    await service.set_default_image_generation_model(processing_tenant, None, updated_by="admin")
    with pytest.raises(images.ImageGenerationError) as cleared:
        await images.resolve_image_generation_model(processing_tenant, None)
    assert str(cleared.value) == no_default
    await service.set_default_image_generation_model(
        processing_tenant, "gemini/gemini-3.1-flash-image", updated_by="admin"
    )
    # Model availability may not remove the workspace default image model.
    with pytest.raises(ModelAccessReferenced) as referenced:
        await service.set_model_availability(
            processing_tenant,
            disabled_providers=[],
            enabled_models=[agent_model, "gemini/gemini-3.8-flash", "openai/gpt-image-2.6-flare"],
            updated_by="admin",
        )
    assert referenced.value.model_ids == ["gemini/gemini-3.1-flash-image"]
    assert await images.resolve_image_generation_model(processing_tenant, None) == "gemini/gemini-3.1-flash-image"
    with pytest.raises(ValueError, match="does not support image generation"):
        await service.set_default_image_generation_model(processing_tenant, "openai/gpt-5.4-mini", updated_by="admin")
