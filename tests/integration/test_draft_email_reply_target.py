"""Real-DB coverage for the draft_email reply target (reply_to_email_id / reply_all)."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.artifacts.summarizers import get_summarizer
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.streaming.artifact_parsers import parse_artifact_xml
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("bootstrapped_tenant")]

_REPLY_TARGET = "3f1c2a9e-8b7d-4c6e-9a51-0d2e4f6a8b1c"


async def _sql(statement: str, **params: object) -> list:
    async with get_async_session() as session:
        result = await session.execute(text(statement), params)
        rows = list(result.mappings().all()) if result.returns_rows else []
        await session.commit()
        return rows


@pytest.fixture
async def conversation_id(bootstrapped_tenant: str):
    register_runtime_catalog_modules()
    await bootstrap_tenant(await get_database())
    identity = uuid4().hex
    await _sql(
        "INSERT INTO conversations(id, owner_user_id, next_conversation_part_seq, origin_type) "
        "VALUES (:id, :user, 0, 'user_chat')",
        id=identity,
        user=canonical_test_user_id(identity),
    )
    try:
        yield identity
    finally:
        await _sql("DELETE FROM conversations WHERE id = :id", id=identity)


async def test_draft_without_known_recipients_is_saved_unaddressed(conversation_id: str) -> None:
    content = parse_artifact_xml(
        "draft_email", "<draft_email><subject>Review</subject><body>Nina owns review.</body></draft_email>"
    )
    draft = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type="draft_email",
        content=content,
        created_by_part_id="msg_asst_call_draft",
    )
    saved = await ArtifactService.get_artifact(draft.id)
    assert saved is not None
    assert saved.content["to"] == ""
    assert saved.content["body"] == "Nina owns review."


async def test_reply_target_round_trips_from_agent_xml_through_create_edit_and_read(conversation_id: str) -> None:
    content = parse_artifact_xml(
        "draft_email",
        "<draft_email><to>priya@example.com</to><cc>jordan@example.com</cc><subject>Re: Renewal</subject>"
        f"<body>Hi Priya, confirming Thursday.</body><reply_to_email_id>{_REPLY_TARGET}</reply_to_email_id>"
        "<reply_all>true</reply_all></draft_email>",
    )

    created = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type="draft_email",
        content=content,
        created_by_part_id="msg_asst_call_reply",
    )
    read_back = await ArtifactService.get_artifact(created.id)

    assert read_back is not None
    assert read_back.content["reply_to_email_id"] == _REPLY_TARGET
    assert read_back.content["reply_all"] is True
    summary_rows = await _sql(
        "SELECT content FROM conversation_parts WHERE conversation_id = :id AND part_type = 'system_event'",
        id=conversation_id,
    )
    assert any(_REPLY_TARGET in json.dumps(row["content"]) for row in summary_rows)

    # The review UI saves edits by replacing the full content; the reply target must survive.
    edited = {**read_back.content, "body": "Hi Priya, confirming Thursday at 2pm."}
    updated = await ArtifactService.update_artifact_content(
        artifact_id=created.id,
        content=edited,
        updated_by_part_id=canonical_test_user_id("reply-editor"),
    )
    assert updated is not None
    reread = await ArtifactService.get_artifact(created.id)
    assert reread is not None
    assert reread.content["reply_to_email_id"] == _REPLY_TARGET
    assert reread.content["reply_all"] is True
    assert reread.content["body"] == "Hi Priya, confirming Thursday at 2pm."


@pytest.mark.parametrize(
    ("content", "error_loc", "error_message"),
    [
        ({"reply_all": True}, (), "reply_all requires reply_to_email_id"),
        ({"reply_to_email_id": "msg-provider-123"}, ("reply_to_email_id",), "should match pattern"),
        ({"reply_to_email_id": _REPLY_TARGET, "reply_all": "yes"}, ("reply_all",), "valid boolean"),
    ],
)
async def test_malformed_reply_target_is_rejected_before_persistence(
    conversation_id: str,
    content: dict[str, object],
    error_loc: tuple[str, ...],
    error_message: str,
) -> None:
    base = {"to": "priya@example.com", "subject": "Re: Renewal", "body": "Hi Priya"}

    with pytest.raises(ArtifactContentValidationError) as exc_info:
        await ArtifactService.create_artifact_with_context(
            conversation_id=conversation_id,
            artifact_type="draft_email",
            content={**base, **content},
            created_by_part_id="msg_asst_call_bad_reply",
        )

    [error] = exc_info.value.errors
    assert tuple(error["loc"]) == error_loc
    assert error_message in error["msg"]
    assert await ArtifactService.get_artifacts_by_conversation(conversation_id) == []


async def test_stored_draft_without_reply_fields_still_reads_summarizes_and_edits(conversation_id: str) -> None:
    artifact_id = f"art_{uuid4().hex}"
    legacy_content = {"to": ["dana@example.com"], "subject": "Renewal", "body": "Can we meet tomorrow?"}
    await _sql(
        """INSERT INTO artifact_instances(id, conversation_id, artifact_type, content, state, created_by_part_id,
                                          updated_by_part_id)
        VALUES (:id, :conversation_id, 'draft_email', CAST(:content AS jsonb), '{}'::jsonb, 'msg_asst_legacy',
                'msg_asst_legacy')""",
        id=artifact_id,
        conversation_id=conversation_id,
        content=json.dumps(legacy_content),
    )

    stored = await ArtifactService.get_artifact(artifact_id)
    assert stored is not None
    assert stored.content == legacy_content
    default = get_artifact_default("draft_email")
    assert default is not None
    summary = get_summarizer(default.summarizer_name)(stored.content)
    assert summary["title"] == "Renewal"
    assert "reply_to_email_id" not in summary

    updated = await ArtifactService.update_artifact_content(
        artifact_id=artifact_id,
        content={**stored.content, "body": "Can we meet Friday?"},
        updated_by_part_id=canonical_test_user_id("legacy-editor"),
    )
    assert updated is not None
    assert updated.content["reply_to_email_id"] is None
    assert updated.content["reply_all"] is False
