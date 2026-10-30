"""Image dispatch crosses real budget admission and durable provider settlement."""

import base64
from decimal import Decimal
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import httpx
from PIL import Image
import pytest
import sqlalchemy as sa

from config.settings import settings
from framework.budget import funder_runtime
from framework.observability.usage_context import LLMUsageContext
from framework.services import openai_image_service as images
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_image_spend_is_admitted_and_settled_with_real_financial_evidence(monkeypatch):
    png = io.BytesIO()
    Image.new("RGB", (1024, 1024)).save(png, format="PNG")
    dispatches = []

    async def provider(request):
        async with sessions() as session:
            phase = await session.scalar(
                sa.text("SELECT phase FROM provider_attempt_evidence WHERE usage_event_key=:key"), {"key": key}
            )
            assert phase == "dispatchable", "Provider traffic requires a committed dispatch checkpoint"
        dispatches.append(request)
        return httpx.Response(
            200,
            json={
                "data": [{"b64_json": base64.b64encode(png.getvalue()).decode()}],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 1056,
                    "total_tokens": 1066,
                    "input_tokens_details": {"text_tokens": 10, "image_tokens": 0},
                },
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        images, "AsyncClient", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(provider))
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
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        key = "image:" + uuid.uuid4().hex
        result = await images.generate_image(
            prompt="a raccoon",
            tenant_id="es268-disposable",
            principal_user_id="test-user",
            usage_context=LLMUsageContext(agent_name="ExampleAgent", budget_context=context),
            usage_event_key=key,
        )
        assert result == png.getvalue()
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
            assert attempt["model_name"] == images.IMAGE_MODEL
            assert attempt["reserved_ceiling_usd"] == Decimal("0.033837")
            usage = (
                await session.execute(
                    sa.text(
                        "SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage' "
                        "AND usage_event_key=:key"
                    ),
                    {"key": key},
                )
            ).scalar_one()
            assert Decimal(usage["total_cost_usd"]) == Decimal("0.033842")


async def test_any_agent_can_generate_a_normal_image_artifact_and_attachment(processing_tenant, monkeypatch):
    from framework.artifacts.defaults import load_artifact_defaults
    from framework.attachments import get_attachment_metadata
    from framework.bootstrap.resource_catalog import sync_resource_defaults
    from framework.database.connection import get_async_session, get_database
    from framework.database.migration_models import Agent, Conversation
    from framework.models.executable import EventType
    from framework.services.artifact_service import ArtifactService
    from framework.tools.runtime_context import build_tool_runtime_context
    from tests.fixtures.principals import canonical_test_user_id
    from tools.internal import generate_image as image_tool

    db = await get_database()
    defaults = [item for item in load_artifact_defaults(strict=True) if item.name == "generated_image"]
    assert len(defaults) == 1
    await sync_resource_defaults(db, [], defaults, {})
    agent_id, conversation_id = str(uuid.uuid4()), str(uuid.uuid4())
    user_id = canonical_test_user_id("image-author")
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="Ordinary configured agent"))
        await session.commit()
        session.add(Conversation(id=conversation_id, agent_id=agent_id, owner_user_id=user_id))
        await session.commit()
    provider = AsyncMock(return_value=b"generated-media")
    storage = SimpleNamespace(
        upload_file=AsyncMock(return_value="attachments/test-output.png"), delete_file=AsyncMock()
    )
    monkeypatch.setattr(image_tool, "generate_image_bytes", provider)
    monkeypatch.setattr("framework.attachments.ingestion.get_s3_service", lambda _tenant: storage)
    events = [
        event
        async for event in image_tool.generate_image.tool_instance.run(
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
    }
    attachment = await get_attachment_metadata(result["image_file_id"], tenant=processing_tenant)
    assert attachment["conversation_id"] == conversation_id
    assert attachment["agent_id"] == agent_id
    assert attachment["uploaded_by_user_id"] == user_id
    assert provider.call_args.kwargs["usage_context"].agent_id == agent_id
    assert provider.call_args.kwargs["principal_user_id"] == user_id
    provider.assert_awaited_once()
    storage.upload_file.assert_awaited_once()
