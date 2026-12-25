from __future__ import annotations

from datetime import datetime, timezone
import uuid

import pytest

from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints.chat_message_persistence import _persist_user_message
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.base import AttachmentData
from agentflow_core.database.connection import get_database
from agentflow_core.utils.datetime_utils import utc_now_aware

# The reused-attachment retry re-persists the message; it must keep the instant the caller chose.
_SENT_AT = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)

pytestmark = [
    pytest.mark.usefixtures("requires_database"),
    pytest.mark.integration,
]


async def _create_attachment(*, file_id: str, conversation_id: str, filename: str) -> None:
    db = await get_database()
    await AttachmentStore(db).create_attachment(
        AttachmentData(
            id=file_id,
            conversation_id=conversation_id,
            filename=filename,
            file_type="txt",
            file_size=1,
            metadata={"uploaded_by_user_id": "auth0|attachment-test"},
            uploaded_at=utc_now_aware(),
        )
    )


@pytest.mark.asyncio
async def test_the_upload_count_covers_every_attachment_of_one_user() -> None:
    """Fails if linking a file to a conversation hides it from its uploader's count, or if users share a count."""
    owner, other = (f"auth0|{uuid.uuid4().hex}" for _ in range(2))
    conversation = await ConversationService.create_conversation(owner_user_id=owner, title="Upload count")
    store = AttachmentStore(await get_database())
    ids = []
    try:
        for uploader, conversation_id in ((owner, conversation.id), (owner, None), (other, None)):
            ids.append(str(uuid.uuid4()))
            await store.create_attachment(
                AttachmentData(
                    id=ids[-1],
                    conversation_id=conversation_id,
                    filename="count.txt",
                    file_type="txt",
                    file_size=1,
                    metadata={"uploaded_by_user_id": uploader},
                    uploaded_at=utc_now_aware(),
                )
            )
        assert [await store.count_uploaded_by(user) for user in (owner, other, "auth0|nobody")] == [2, 1, 0]
    finally:
        for attachment_id in ids:
            await store.delete_attachment(attachment_id)
        await ConversationService.delete_conversation(conversation.id)


@pytest.mark.asyncio
async def test_reused_attachment_persists_message_and_keeps_original_part_link() -> None:
    conversation = await ConversationService.create_conversation(
        owner_user_id="auth0|attachment-test",
        title="Reused attachment persistence test",
    )
    reused_id = f"attachment-reused-{uuid.uuid4().hex}"
    fresh_id = f"attachment-fresh-{uuid.uuid4().hex}"
    first_part_id = f"part-existing-{uuid.uuid4().hex}"
    message_id = f"part-reuse-{uuid.uuid4().hex}"
    db = await get_database()

    try:
        await _create_attachment(file_id=reused_id, conversation_id=conversation.id, filename="old.txt")
        await _create_attachment(file_id=fresh_id, conversation_id=conversation.id, filename="new.txt")
        await ConversationService.add_user_message_part(
            conversation_id=conversation.id,
            content="first message",
            seq=0,
            part_id=first_part_id,
            attachment_ids=[reused_id],
        )

        persisted = await _persist_user_message(
            conversation_id=conversation.id,
            message_id=message_id,
            content="compare both files",
            seq=1,
            log_label="integration test",
            started_at=_SENT_AT,
            user_turn_metadata={
                "attachments": [
                    {"file_id": reused_id, "filename": "old.txt", "file_type": "txt"},
                    {"file_id": fresh_id, "filename": "new.txt", "file_type": "txt"},
                ]
            },
            attachment_ids=[reused_id, fresh_id],
        )

        reused = await AttachmentStore(db).get_attachment(reused_id)
        fresh = await AttachmentStore(db).get_attachment(fresh_id)
        assert persisted.id == message_id
        assert persisted.started_at == _SENT_AT
        assert persisted.extra_metadata["attachment_reference_ids"] == [reused_id]
        assert reused is not None
        assert reused.conversation_id == conversation.id
        assert reused.part_id == first_part_id
        assert fresh is not None
        assert fresh.conversation_id == conversation.id
        assert fresh.part_id == message_id
        parts = await ConversationService.get_conversation_parts(conversation.id, limit=None)
        messages = TimelineBuilder(
            parts,
            metrics=[],
            attachments=await AttachmentStore(db).get_conversation_attachments(conversation.id),
        ).build()
        persisted_message = next(message for message in messages if message["id"] == message_id)
        assert [attachment["file_id"] for attachment in persisted_message["attachments"]] == [fresh_id, reused_id]
    finally:
        await AttachmentStore(db).delete_attachment(reused_id)
        await AttachmentStore(db).delete_attachment(fresh_id)
        await ConversationService.delete_conversation(conversation.id)


@pytest.mark.asyncio
async def test_cross_conversation_attachment_reuse_persists_reference() -> None:
    source_conversation = await ConversationService.create_conversation(
        owner_user_id="auth0|attachment-test",
        title="Source attachment authorization test",
    )
    destination_conversation = await ConversationService.create_conversation(
        owner_user_id="auth0|attachment-test",
        title="Destination attachment authorization test",
    )
    reused_id = f"attachment-cross-conversation-{uuid.uuid4().hex}"
    first_part_id = f"part-source-{uuid.uuid4().hex}"
    db = await get_database()

    try:
        await _create_attachment(file_id=reused_id, conversation_id=source_conversation.id, filename="source.txt")
        await ConversationService.add_user_message_part(
            conversation_id=source_conversation.id,
            content="source message",
            seq=0,
            part_id=first_part_id,
            attachment_ids=[reused_id],
        )

        message_id = f"part-destination-{uuid.uuid4().hex}"
        persisted = await _persist_user_message(
            conversation_id=destination_conversation.id,
            message_id=message_id,
            content="reuse the source file",
            seq=0,
            log_label="integration test",
            started_at=_SENT_AT,
            user_turn_metadata={"attachments": [{"file_id": reused_id, "filename": "source.txt", "file_type": "txt"}]},
            attachment_ids=[reused_id],
        )

        assert persisted.id == message_id
        assert persisted.extra_metadata["attachment_reference_ids"] == [reused_id]
        destination_parts = await ConversationService.get_conversation_parts(destination_conversation.id, limit=None)
        assert [part.id for part in destination_parts] == [message_id]
        attachment = await AttachmentStore(db).get_attachment(reused_id)
        assert attachment is not None
        assert attachment.conversation_id == source_conversation.id
        assert attachment.part_id == first_part_id
        messages = TimelineBuilder(
            destination_parts,
            metrics=[],
            attachments=await AttachmentStore(db).get_conversation_attachments(destination_conversation.id),
        ).build()
        assert messages[0]["attachments"] == [
            {
                "file_id": reused_id,
                "original_name": "source.txt",
                "file_type": "txt",
            }
        ]
    finally:
        await AttachmentStore(db).delete_attachment(reused_id)
        await ConversationService.delete_conversation(source_conversation.id)
        await ConversationService.delete_conversation(destination_conversation.id)
