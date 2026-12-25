"""Prompt preview sends an uploaded image attachment to the model exactly as chat does.

The image is uploaded through the real attachments route and previewed through the real preview route against the
session tenant database. S3 is served in memory at the botocore boundary and the upload-time vision description is
stubbed at the provider call; everything between runs as in production.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Iterator
import io
import os
from uuid import uuid4

import httpx
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import text

from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints import shared as shared_endpoint
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.vision.analyzer import VisionAnalyzer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.tools.kb_files_world import in_memory_s3, isolated_provider_environment

pytestmark = [pytest.mark.integration, pytest.mark.database]

_VISION_MODEL = "openai/gpt-5.4"
# The development bypass principal is the tenant admin that prompt preview requires.
_ADMIN_SUBJECT = "auth0|tenant-admin"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def provider_boundary(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local-count-only-key")

    async def _describe(self, image_bytes: bytes, prompt: str, mime_type: str = "image/png", **_kwargs) -> str:
        return "A red rectangle."

    monkeypatch.setattr(VisionAnalyzer, "analyze_image_from_bytes", _describe)
    environment = isolated_provider_environment()
    next(environment)
    with in_memory_s3(os.environ["TENANT"]):
        yield
    next(environment, None)


@pytest.fixture
async def prompt_preview_client(app_dependency_overrides, provider_boundary: None) -> AsyncIterator[AsyncClient]:
    tenant = os.environ["TENANT"]
    set_current_tenant(tenant)
    await close_database()
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id(_ADMIN_SUBJECT),
        email="tenant-admin@example.com",
        tenant_name=tenant,
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            yield http_client
    finally:
        shared_endpoint.set_agent_registry(previous_registry)
        await close_database()
        set_current_tenant(None)


@pytest.fixture
async def agent_conversation(prompt_preview_client: AsyncClient) -> AsyncIterator[tuple[str, str]]:
    agent_id = str(uuid4())
    await AgentCatalogStore(await get_database()).create_agent(
        AgentConfig(
            id=agent_id,
            name=f"PreviewImage{uuid4().hex}",
            description="Prompt preview image agent",
            is_system_agent=False,
            llm_config={"model": "anthropic/claude-sonnet-4-6"},
        )
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id(_ADMIN_SUBJECT), title="Preview image", agent_id=agent_id
    )
    try:
        yield agent_id, conversation.id
    finally:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(text("DELETE FROM attachments WHERE conversation_id = :id"), {"id": conversation.id})
            await session.commit()
        await ConversationService.delete_conversation(conversation.id)
        async with (await get_database()).async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


async def test_preview_includes_uploaded_image_as_chat_sends_it(
    prompt_preview_client: AsyncClient, agent_conversation: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from agentflow_core.llm.providers import chat as provider_chat

    agent_id, conversation_id = agent_conversation
    image = _png()
    requests = []
    unavailable = False

    async def count_transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.extensions["timeout"]["read"] == 30
        if unavailable:
            return httpx.Response(429, headers={"retry-after": "60"}, json={"error": {"message": "local limit"}})
        assert request.url.path == "/v1/messages/count_tokens"
        assert request.headers["x-api-key"] == "local-count-only-key"
        body = json.loads(request.content)
        assert body["model"] == "claude-sonnet-4-6"
        assert "max_tokens" not in body and "stream" not in body
        blocks = body["messages"][-1]["content"]
        assert {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(image).decode("ascii")},
        } in blocks
        return httpx.Response(200, json={"input_tokens": 413})

    upload = await prompt_preview_client.post(
        f"/api/v1/agents/{agent_id}/attachments",
        data={"conversation_id": conversation_id},
        files={"file": ("chart.png", image, "image/png")},
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file_id"]

    preview = await prompt_preview_client.post(
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"message": "What is in this image?", "attachment_ids": [file_id], "model": _VISION_MODEL},
    )

    assert preview.status_code == 200, preview.text
    user_content = preview.json()["messages"][-1]["content"]
    image_parts = [part for part in user_content if part["type"] == "image_url"]
    assert image_parts == [
        {
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{base64.b64encode(image).decode('ascii')}", "detail": "high"},
        }
    ]
    assert preview.json()["token_count_method"] == "local_estimate"
    assert preview.json()["token_count_model"] == _VISION_MODEL
    assert requests == []

    db = await get_database()
    async with db.async_session_factory() as session:
        before = await session.scalar(text("SELECT count(*) FROM llm_usage_events"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(count_transport)) as provider:
        monkeypatch.setattr(provider_chat, "get_shared_http_client", lambda: provider)
        local = await prompt_preview_client.post(
            f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
            json={
                "message": "What is in this image?",
                "attachment_ids": [file_id],
            },
        )
        assert local.status_code == 200, local.text
        assert local.json()["provider_token_count_available"] is True
        assert local.json()["token_count_model"] == "anthropic/claude-sonnet-4-6"
        assert local.json()["token_count_method"] == "local_estimate"
        assert requests == []
        counted = await prompt_preview_client.post(
            f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
            json={
                "message": "What is in this image?",
                "attachment_ids": [file_id],
                "model": "anthropic/claude-sonnet-4-6",
                "token_count_mode": "provider",
            },
        )
    assert counted.status_code == 200, counted.text
    assert counted.json()["tokens_estimated"] == 413
    assert counted.json()["token_count_method"] == "provider_estimate"
    assert counted.json()["provider_token_count_available"] is True
    assert len(requests) == 1

    unavailable = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(count_transport)) as provider:
        monkeypatch.setattr(provider_chat, "get_shared_http_client", lambda: provider)
        failed = await prompt_preview_client.post(
            f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
            json={
                "message": "What is in this image?",
                "attachment_ids": [file_id],
                "model": "anthropic/claude-sonnet-4-6",
                "token_count_mode": "provider",
            },
        )
        assert failed.status_code == 503, failed.text
        assert failed.json()["code"] == "provider_token_count_unavailable"
        assert len(requests) == 2  # A free preflight is still a single bounded attempt.
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM llm_usage_events")) == before

    unsupported = await prompt_preview_client.post(
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"message": "Count only", "model": _VISION_MODEL, "token_count_mode": "provider"},
    )
    assert unsupported.status_code == 422, unsupported.text
    assert unsupported.json()["code"] == "prompt_preview_invalid"
    assert len(requests) == 2
