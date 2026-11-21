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

from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import text

from app.asgi import app
from app.endpoints import shared as shared_endpoint
from app.middleware.auth0_middleware import get_current_user
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.models.agent_models import AgentConfig
from framework.services.conversation_service import ConversationService
from framework.vision.analyzer import VisionAnalyzer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.tools.kb_files_world import install_in_memory_s3, isolated_provider_environment

pytestmark = [pytest.mark.integration, pytest.mark.database]

_VISION_MODEL = "openai/gpt-5.4"
# The development bypass principal is the tenant admin that prompt preview requires.
_ADMIN_SUBJECT = "dev|local-dev-user"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def provider_boundary(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def _describe(self, image_bytes: bytes, prompt: str, mime_type: str = "image/png", **_kwargs) -> str:
        return "A red rectangle."

    monkeypatch.setattr(VisionAnalyzer, "analyze_image_from_bytes", _describe)
    environment = isolated_provider_environment()
    next(environment)
    install_in_memory_s3(os.environ["TENANT"])
    yield
    next(environment, None)


@pytest.fixture
async def client(provider_boundary: None) -> AsyncIterator[AsyncClient]:
    tenant = os.environ["TENANT"]
    set_current_tenant(tenant)
    await close_database()
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id(_ADMIN_SUBJECT),
        email="local-dev-user@example.com",
        tenant_name=tenant,
        principal_type="user",
        token_scopes=[],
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
        app.dependency_overrides.pop(get_current_user, None)
        await close_database()
        set_current_tenant(None)


@pytest.fixture
async def agent_conversation(client: AsyncClient) -> AsyncIterator[tuple[str, str]]:
    agent_id = str(uuid4())
    await (await get_database()).create_agent(
        AgentConfig(
            id=agent_id,
            name=f"PreviewImage{uuid4().hex}",
            description="Prompt preview image agent",
            is_system_agent=False,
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
    client: AsyncClient, agent_conversation: tuple[str, str]
) -> None:
    agent_id, conversation_id = agent_conversation
    image = _png()

    upload = await client.post(
        f"/api/v1/agents/{agent_id}/attachments",
        data={"conversation_id": conversation_id},
        files={"file": ("chart.png", image, "image/png")},
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file_id"]

    preview = await client.post(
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
