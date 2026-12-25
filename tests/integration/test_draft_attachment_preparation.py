"""Draft attachment preparation against the conversation's real upload catalog."""

import uuid

import pytest

from agentflow_core.artifacts.authored_content import AuthoredArtifactContent
from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.artifacts.specs import normalize_artifact_content
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Conversation

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def _conversation() -> str:
    db = await get_database()
    conversation_id = f"conv_{uuid.uuid4().hex[:12]}"
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat", title="Draft attachment fixture"))
        await session.commit()
    return conversation_id


@pytest.mark.parametrize("attachments", ["brief.pdf", "brief.pdf, notes.pdf", ["brief.pdf"], {"name": "brief.pdf"}])
async def test_filename_shorthand_and_non_list_attachments_are_rejected(attachments: object) -> None:
    preparer = AuthoredArtifactContent(await _conversation())

    with pytest.raises(AuthoredArtifactValidationError, match="must be a JSON array of attachment objects"):
        await preparer.prepare(
            "draft_email",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "attachments": attachments},
        )


async def test_structured_attachment_without_an_upload_keeps_only_authored_fields() -> None:
    preparer = AuthoredArtifactContent(await _conversation())

    prepared = await preparer.prepare(
        "draft_email",
        {
            "to": "a@example.com",
            "subject": "Hi",
            "body": "Hello",
            "attachments": '[{"file_id": "file-1", "name": "brief.pdf"}, {"name": "notes.pdf"}]',
        },
    )

    assert prepared["attachments"] == [{"file_id": "file-1", "name": "brief.pdf"}, {"name": "notes.pdf"}]
    assert normalize_artifact_content("draft_email", prepared)["attachments"] == [
        {"file_id": "file-1", "name": "brief.pdf", "size": None, "type": None, "content_type": None},
        {"file_id": None, "name": "notes.pdf", "size": None, "type": None, "content_type": None},
    ]
