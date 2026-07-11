"""Integration test for artifact-anchored attachment download authorization.

Reproduces the podcast 404: ``attachments.conversation_id`` is
``ondelete=SET NULL`` so DB-layer conversation resets/replays orphan
attachments. The artifact-anchored download path survives this race because
``artifact_instances.conversation_id`` carries the canonical link.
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
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "syncly")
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
        raw_token=None,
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


def _stub_s3_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace S3 download with an in-memory byte string so we don't hit S3."""
    from framework.services import s3_service as s3_service_module

    class _StubS3:
        async def download_file(self, s3_key: str, return_content: bool = True):  # noqa: ARG002
            return b"fake-mp3-bytes"

    monkeypatch.setattr(s3_service_module, "get_s3_service", lambda tenant: _StubS3())  # noqa: ARG005


async def test_orphaned_attachment_downloads_via_artifact_anchor(
    viewer_client,
    monkeypatch: pytest.MonkeyPatch,
):
    conversation_id = None
    file_id = f"file_{uuid.uuid4().hex[:12]}"

    # Conversation owner is the viewer; original uploader is a different user
    # so the legacy uploader-fallback can't paper over the orphan.
    conversation = await ConversationService.create_conversation(
        owner_user_id=VIEWER_ID,
        title="podcast download via artifact",
    )
    conversation_id = conversation.id

    try:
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

        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="podcast_episode",
            created_by_part_id="part_podcast",
            content={
                "title": "Episode 1",
                "audio_file_id": file_id,
                "audio_filename": "episode.mp3",
            },
        )

        # Orphan the attachment — the row remains but loses its conversation link.
        await _null_attachment_conversation(file_id)

        _stub_s3_download(monkeypatch)

        async with viewer_client as client:
            # 1. Legacy path (no artifact_id) returns 404 — orphan + viewer is
            #    not uploader means both auth strategies fail.
            resp_legacy = await client.get(f"/api/v1/attachments/{file_id}/download")
            assert resp_legacy.status_code == 404, resp_legacy.text

            # 2. Artifact-anchored path returns 200 — the artifact's
            #    conversation link is intact and the viewer owns the conversation.
            resp_with_artifact = await client.get(
                f"/api/v1/attachments/{file_id}/download",
                params={"artifact_id": artifact.id},
            )
            assert resp_with_artifact.status_code == 200, resp_with_artifact.text
            assert resp_with_artifact.content == b"fake-mp3-bytes"

            # 3. Spoofing an unreferenced file_id against the artifact must 403,
            #    not 200 — the security check verifies file_id is in the
            #    artifact's content.
            other_file_id = f"file_{uuid.uuid4().hex[:12]}"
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
