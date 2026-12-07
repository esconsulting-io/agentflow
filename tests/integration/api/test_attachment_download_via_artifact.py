"""Integration tests for artifact-anchored attachment download authorization.

An artifact reference may supplement attachment provenance, but it cannot
replace it: artifact content is editable, while ``attachments.conversation_id``
is the durable authorization link. Once that link is NULL, access fails closed.
"""

from __future__ import annotations

import os
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.attachments import save_attachment_metadata
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "contoso")
VIEWER_ID = f"auth0|viewer-{uuid.uuid4().hex[:8]}"
UPLOADER_ID = f"auth0|uploader-{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield


@pytest.fixture
def viewer_client():
    """Viewer is the conversation owner but NOT the original uploader —
    isolates the artifact-anchored auth path from the legacy uploader fallback."""
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=VIEWER_ID,
        email="viewer@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def _null_attachment_conversation(file_id: str) -> None:
    """Simulate the orphan condition by NULLing ``attachments.conversation_id``."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE attachments SET conversation_id = NULL WHERE id = :id"),
            {"id": file_id},
        )
        await session.commit()


def _forbid_s3_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail if authorization reaches storage for a rejected attachment."""
    from framework.services import s3_service as s3_service_module

    class _UnexpectedS3:
        async def download_file(self, s3_key: str, return_content: bool = True):  # noqa: ARG002
            pytest.fail("S3 download must not run before orphaned attachment authorization succeeds")

    monkeypatch.setattr(s3_service_module, "get_s3_service", lambda tenant: _UnexpectedS3())  # noqa: ARG005
    monkeypatch.setattr("app.endpoints.attachments.get_s3_service", lambda tenant: _UnexpectedS3())  # noqa: ARG005


async def _save_audio_attachment(conversation_id: str, file_id: str) -> None:
    await save_attachment_metadata(
        {
            "file_id": file_id,
            "original_name": "episode.mp3",
            "file_type": "audio",
            "file_size": 1024,
            "conversation_id": conversation_id,
            "agent_id": "universal",
            "uploaded_by_user_id": UPLOADER_ID,
            "estimated_tokens": 0,
            "summary": "",
            "s3_key": f"tenant/{TENANT}/{file_id}.mp3",
            "file_path": f"tenant/{TENANT}/{file_id}.mp3",
        },
        tenant=TENANT,
    )


async def _stored_episode(conversation_id: str, file_id: str):
    """A podcast row in the shape stored before episodes were authored: no hosts, script or language."""
    return await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type="podcast_episode",
        created_by_part_id="part_podcast",
        content={"title": "Episode 1", "audio_file_id": file_id, "audio_filename": "episode.mp3"},
        state={"stream_status": "complete"},
        validate_content=False,
    )


async def test_stored_episode_from_before_authoring_still_loads_and_downloads(
    viewer_client,
    monkeypatch: pytest.MonkeyPatch,
):
    from framework.services import s3_service as s3_service_module

    class _Storage:
        async def download_file(self, s3_key: str, return_content: bool = True):  # noqa: ARG002
            return b"stored-mp3"

    monkeypatch.setattr(s3_service_module, "get_s3_service", lambda tenant: _Storage())  # noqa: ARG005
    monkeypatch.setattr("app.endpoints.attachments.get_s3_service", lambda tenant: _Storage())  # noqa: ARG005
    file_id = str(uuid.uuid4())
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id(VIEWER_ID), title="stored podcast"
    )
    try:
        await _save_audio_attachment(conversation.id, file_id)
        artifact = await _stored_episode(conversation.id, file_id)

        async with viewer_client as client:
            loaded = await client.get(f"/api/v1/artifacts/{artifact.id}")
            assert loaded.status_code == 200, loaded.text
            assert loaded.json()["content"] == {
                "title": "Episode 1",
                "audio_file_id": file_id,
                "audio_filename": "episode.mp3",
            }
            downloaded = await client.get(
                f"/api/v1/attachments/{file_id}/download", params={"artifact_id": artifact.id}
            )
            assert downloaded.status_code == 200, downloaded.text
            assert downloaded.content == b"stored-mp3"
    finally:
        await ConversationService.delete_conversation(conversation.id)


async def test_orphaned_attachment_is_not_authorized_by_editable_artifact_reference(
    viewer_client,
    monkeypatch: pytest.MonkeyPatch,
):
    conversation_id = None
    file_id = str(uuid.uuid4())

    # Conversation owner is the viewer; original uploader is a different user
    # so the legacy uploader-fallback can't paper over the orphan.
    conversation = await ConversationService.create_conversation(
        owner_user_id=VIEWER_ID,
        title="podcast download via artifact",
    )
    conversation_id = conversation.id

    try:
        await _save_audio_attachment(conversation_id, file_id)

        artifact = await _stored_episode(conversation_id, file_id)

        # Orphan the attachment — the row remains but loses its conversation link.
        await _null_attachment_conversation(file_id)

        _forbid_s3_download(monkeypatch)

        async with viewer_client as client:
            # 1. Legacy path (no artifact_id) returns 404 — orphan + viewer is
            #    not uploader means both auth strategies fail.
            resp_legacy = await client.get(f"/api/v1/attachments/{file_id}/download")
            assert resp_legacy.status_code == 404, resp_legacy.text

            # 2. Artifact content is editable, so its file reference cannot
            #    substitute for the attachment's now-missing provenance.
            resp_with_artifact = await client.get(
                f"/api/v1/attachments/{file_id}/download",
                params={"artifact_id": artifact.id},
            )
            assert resp_with_artifact.status_code == 403, resp_with_artifact.text

            # 3. Spoofing an unreferenced file_id against the artifact must 403,
            #    not 200 — the security check verifies file_id is in the
            #    artifact's content.
            other_file_id = str(uuid.uuid4())
            resp_wrong_file = await client.get(
                f"/api/v1/attachments/{other_file_id}/download",
                params={"artifact_id": artifact.id},
            )
            assert resp_wrong_file.status_code == 403

            # 4. A bogus artifact_id must 403.
            resp_bogus_artifact = await client.get(
                f"/api/v1/attachments/{file_id}/download",
                params={"artifact_id": "art_does_not_exist"},
            )
            assert resp_bogus_artifact.status_code == 403
    finally:
        if conversation_id is not None:
            await ConversationService.delete_conversation(conversation_id)
