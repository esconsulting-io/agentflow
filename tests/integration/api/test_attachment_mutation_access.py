"""Who may add files to a conversation and who may delete them, through the real attachment routes.

Uploading into a conversation follows the artifact-edit rule: editor access, or viewer access to a workflow
conversation with an active review marker for the caller. Deleting a file requires being its uploader or a tenant
admin; every other caller, including conversation editors, gets the same 404 as a caller who cannot see the file.
Attachment listings report that same delete decision per row as ``can_delete``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from agentflow_core.app.endpoints import attachments
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.attachments import ingestion, save_attachment_metadata
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    Agent,
    Attachment,
    Conversation,
    ConversationGrant,
    ConversationMarker,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.database]


class _RecordingS3:
    """Stands in for tenant storage; attachment routes upload originals and their stored text, and delete both."""

    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.uploaded: set[str] = set()

    async def upload_file(self, _local_path, prefix, *parts, metadata=None, content_type=None):  # noqa: ARG002
        key = "/".join((prefix, *parts))
        self.uploaded.add(key)
        return key

    async def upload_bytes_if_absent(self, _content, key, *, content_type):  # noqa: ARG002
        self.uploaded.add(key)
        return True

    async def file_exists(self, key: str) -> bool:
        return key in self.uploaded

    async def delete_file(self, key: str) -> None:
        self.deleted.append(key)


@dataclass(frozen=True)
class _Conversation:
    tenant: str
    agent_id: str
    conversation_id: str
    owner: AuthenticatedPrincipal
    editor: AuthenticatedPrincipal
    viewer: AuthenticatedPrincipal
    admin: AuthenticatedPrincipal
    s3: _RecordingS3


async def _add_conversation(
    agent_id: str, owner: AuthenticatedPrincipal, members: dict[str, AuthenticatedPrincipal], *, origin_type: str
) -> str:
    conversation_id = str(uuid4())
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(
            Conversation(id=conversation_id, origin_type=origin_type, agent_id=agent_id, owner_user_id=owner.user_id)
        )
        await session.flush()
        session.add_all(
            ConversationGrant(
                id=str(uuid4()),
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=member.user_id,
                access_level=level,
                grant_source="owner" if level == "owner" else "share",
            )
            for level, member in (("owner", owner), *members.items())
        )
        await session.commit()
    return conversation_id


def _principal(tenant: str, *, admin: bool = False) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=f"attachment-member-{uuid4()}",
        tenant_name=tenant,
        token_scopes=["agentflow:admin"] if admin else [],
    )


@pytest.fixture
async def shared_conversation(processing_tenant, monkeypatch) -> AsyncIterator[_Conversation]:
    tenant = processing_tenant
    owner, editor, viewer = (_principal(tenant) for _ in range(3))
    admin = _principal(tenant, admin=True)
    agent_id = str(uuid4())
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"AttachmentMutation{agent_id[:8]}", is_system_agent=False))
        await session.commit()
    conversation_id = await _add_conversation(
        agent_id, owner, {"editor": editor, "viewer": viewer}, origin_type="user_chat"
    )
    s3 = _RecordingS3()
    monkeypatch.setattr(ingestion, "get_s3_service", lambda _tenant: s3)
    yield _Conversation(tenant, agent_id, conversation_id, owner, editor, viewer, admin, s3)


def _client(principal: AuthenticatedPrincipal) -> AsyncClient:
    app = FastAPI()
    app.include_router(attachments.router, prefix="/api/v1")
    app.include_router(attachments.universal_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _upload(principal: AuthenticatedPrincipal, conversation_id: str, *, agent_id: str | None = None):
    path = f"/api/v1/agents/{agent_id}/attachments" if agent_id else "/api/v1/attachments"
    async with _client(principal) as client:
        return await client.post(
            path,
            data={"conversation_id": conversation_id},
            files={"file": ("notes.txt", b"quarterly notes", "text/plain")},
        )


async def _list(principal: AuthenticatedPrincipal, conversation_id: str | None) -> dict[str, bool]:
    params = {"limit": 100} if conversation_id is None else {"conversation_id": conversation_id}
    async with _client(principal) as client:
        response = await client.get("/api/v1/attachments", params=params)
    assert response.status_code == 200, response.text
    return {item["file_id"]: item["can_delete"] for item in response.json()["attachments"]}


async def _delete(principal: AuthenticatedPrincipal, file_id: str, *, agent_id: str | None = None):
    path = f"/api/v1/agents/{agent_id}/attachments/{file_id}" if agent_id else f"/api/v1/attachments/{file_id}"
    async with _client(principal) as client:
        return await client.delete(path)


async def _stored_ids(conversation_id: str) -> set[str]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.scalars(select(Attachment.id).where(Attachment.conversation_id == conversation_id))
        return set(rows.all())


async def test_conversation_viewer_cannot_add_files(shared_conversation):
    conv = shared_conversation

    universal = await _upload(conv.viewer, conv.conversation_id)
    assert universal.status_code == 400, universal.text
    assert universal.json()["detail"] == f"conversation_id not found: {conv.conversation_id}"
    agent_scoped = await _upload(conv.viewer, conv.conversation_id, agent_id=conv.agent_id)
    assert agent_scoped.status_code == 404, agent_scoped.text
    assert await _stored_ids(conv.conversation_id) == set()

    added = await _upload(conv.editor, conv.conversation_id)
    assert added.status_code == 200, added.text
    assert await _stored_ids(conv.conversation_id) == {added.json()["file_id"]}


async def test_only_the_uploader_or_a_tenant_admin_deletes_a_file(shared_conversation):
    conv = shared_conversation
    uploaded = await _upload(conv.owner, conv.conversation_id)
    assert uploaded.status_code == 200, uploaded.text
    file_id, agent_file_id = uploaded.json()["file_id"], str(uuid4())
    await save_attachment_metadata(
        {
            "file_id": agent_file_id,
            "original_name": "agent-notes.txt",
            "file_type": ".txt",
            "file_size": 15,
            "conversation_id": conv.conversation_id,
            "agent_id": conv.agent_id,
            "uploaded_by_user_id": conv.owner.user_id,
            "estimated_tokens": 3,
            "summary": "Agent-scoped fixture",
            "s3_key": f"attachments/{conv.agent_id}/{agent_file_id}_agent-notes.txt",
        },
        tenant=conv.tenant,
    )

    for member in (conv.viewer, conv.editor):
        refused = await _delete(member, file_id)
        assert refused.status_code == 404, refused.text
        assert refused.json()["detail"] == "Attachment not found"
        refused_via_agent = await _delete(member, agent_file_id, agent_id=conv.agent_id)
        assert refused_via_agent.status_code == 404, refused_via_agent.text
    assert await _stored_ids(conv.conversation_id) == {file_id, agent_file_id}
    assert conv.s3.deleted == []

    assert (await _delete(conv.owner, file_id)).status_code == 200
    assert (await _delete(conv.admin, agent_file_id, agent_id=conv.agent_id)).status_code == 200
    assert await _stored_ids(conv.conversation_id) == set()
    # Both originals, plus the stored text of the uploaded file (the fixture row was never read).
    assert len(conv.s3.deleted) == 3
    assert len([key for key in conv.s3.deleted if key.endswith(".text-v1.json")]) == 1


async def test_workflow_reviewer_adds_files_while_review_is_active(shared_conversation):
    conv = shared_conversation
    reviewer = _principal(conv.tenant)
    workflow_id = await _add_conversation(
        conv.agent_id, conv.owner, {"viewer": reviewer, "editor": conv.editor}, origin_type="workflow_chat"
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(
            ConversationGrant(
                id=str(uuid4()),
                conversation_id=workflow_id,
                grantee_type="user",
                grantee_id=conv.viewer.user_id,
                access_level="viewer",
                grant_source="share",
            )
        )
        session.add(
            ConversationMarker(
                id=str(uuid4()),
                conversation_id=workflow_id,
                user_id=reviewer.user_id,
                kind="needs_review",
                state="active",
                source_type="artifact",
                source_id=f"art_{uuid4().hex}",
            )
        )
        await session.commit()

    refused = await _upload(conv.viewer, workflow_id)
    assert refused.status_code == 400, refused.text
    added = await _upload(reviewer, workflow_id)
    assert added.status_code == 200, added.text
    assert added.json()["can_delete"] is True
    assert await _stored_ids(workflow_id) == {added.json()["file_id"]}

    async with db.async_session_factory() as session:
        marker = await session.scalar(
            select(ConversationMarker).where(ConversationMarker.conversation_id == workflow_id)
        )
        marker.state = "resolved"
        await session.commit()
    after_review = await _upload(reviewer, workflow_id)
    assert after_review.status_code == 400, after_review.text


async def test_listings_report_the_delete_decision(shared_conversation):
    conv = shared_conversation
    owner_file = (await _upload(conv.owner, conv.conversation_id)).json()["file_id"]
    editor_file = (await _upload(conv.editor, conv.conversation_id)).json()["file_id"]

    assert await _list(conv.owner, conv.conversation_id) == {owner_file: True, editor_file: False}
    assert await _list(conv.editor, conv.conversation_id) == {owner_file: False, editor_file: True}
    assert await _list(conv.viewer, conv.conversation_id) == {owner_file: False, editor_file: False}
    assert await _list(conv.admin, None) == {owner_file: True, editor_file: True}
