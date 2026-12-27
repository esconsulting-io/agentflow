"""``update_artifact`` is the one way a saved artifact changes, guarded by its content hash and by review resolution.

Runs the real tool and the real user edit path against a bootstrapped tenant database.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.writer import ArtifactContentLockedError
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.base import ConversationGrantData
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.exceptions import OptimisticLockError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.executable import EventType
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("bootstrapped_tenant")]

_DRAFT = {"to": "priya@example.com", "subject": "Renewal", "body": "Confirming Thursday."}


@pytest.fixture
async def revision_world(bootstrapped_tenant: str):  # noqa: ARG001 - binds the tenant
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    conversation_id = uuid4().hex
    user_id = canonical_test_user_id(conversation_id)
    async with get_async_session() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO conversations(id, owner_user_id, next_conversation_part_seq, origin_type) "
                "VALUES (:id, :user, 0, 'user_chat')"
            ),
            {"id": conversation_id, "user": user_id},
        )
    await ConversationGrantStore(db).upsert_conversation_grant(
        ConversationGrantData(
            conversation_id=conversation_id,
            grantee_type="user",
            grantee_id=user_id,
            access_level="editor",
            grant_source="direct_share",
        )
    )
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert main is not None
    agent = await AgentFactory.create_from_db(main.id)
    await agent.bind_runtime_artifact_types(RuntimeContext(memory_enabled=True))
    try:
        yield conversation_id, user_id, main.id
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})


async def _update(revision_world: tuple[str, str, str], **arguments: Any) -> dict[str, Any]:
    conversation_id, user_id, agent_id = revision_world
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid4().hex}",
        conversation_id=conversation_id,
        message_id=f"msg_{uuid4().hex}",
        agent_id=agent_id,
        user_id=user_id,
        request_context=RuntimeContext(memory_enabled=True),
    )
    tool = tool_registry.get_tool("update_artifact")
    assert tool is not None
    events = [event async for event in tool.run(input=json.dumps(arguments), runtime=runtime)]
    errors = [event.content for event in events if event.type == EventType.ERROR]
    if errors:
        return errors[0]
    return next(
        event.content for event in reversed(events) if isinstance(event.content, dict) and "saved" in event.content
    )


async def test_update_artifact_revises_in_place_and_refuses_stale_and_sent_drafts(revision_world) -> None:
    """Fails when a hash-guarded revision does not land on the same artifact, a stale hash still writes, or a sent
    draft's content can still change through update_artifact or the user edit path."""
    conversation_id, user_id, _agent_id = revision_world
    draft = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type="draft_email",
        content=_DRAFT,
        created_by_part_id="msg_original",
    )
    first_hash = canonical_json_hash(draft.content)

    saved = await _update(
        revision_world,
        artifact_id=draft.id,
        expected_content_hash=first_hash,
        patch={"format": "text", "operations": [{"path": "/body", "old_text": "Thursday", "new_text": "Friday"}]},
    )
    revised = await ArtifactService.get_artifact(draft.id)
    assert revised is not None and revised.content["body"] == "Confirming Friday."
    assert (saved["saved"], saved["artifact_ids"], saved["content_hash"]) == (
        True,
        [draft.id],
        canonical_json_hash(revised.content),
    )
    assert [artifact.id for artifact in await ArtifactService.get_artifacts_by_conversation(conversation_id)] == [
        draft.id
    ]

    stale = await _update(revision_world, artifact_id=draft.id, expected_content_hash=first_hash, content=_DRAFT)
    assert stale["error_type"] == "ArtifactContentChanged"

    await ArtifactService.update_artifact_state(draft.id, {"sent": True, "sent_at": "2026-11-24T10:00:00Z"})
    sent = await ArtifactService.get_artifact(draft.id)
    assert sent is not None
    locked = await _update(
        revision_world,
        artifact_id=draft.id,
        expected_content_hash=canonical_json_hash(sent.content),
        content={**_DRAFT, "body": "Rewritten after sending."},
    )
    assert (locked["error_type"], locked["error_message"]) == (
        "ArtifactContentLocked",
        "This draft_email artifact is already sent, so its content can no longer change. "
        "Create a new artifact for a different version.",
    )
    with pytest.raises(ArtifactContentLockedError):
        await ArtifactService.update_artifact_content_for_user(
            draft.id, {**_DRAFT, "body": "Edited in the panel."}, "msg_user_edit", user_id
        )
    unchanged = await ArtifactService.get_artifact(draft.id)
    assert unchanged is not None and unchanged.content == sent.content


async def test_edit_existing_task_draft_preserves_identity_and_rejects_stale_edits(revision_world) -> None:
    """A saved chat task can acquire structured fields without losing its notes or overwriting newer edits."""

    conversation_id, user_id, _ = revision_world
    draft = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type="work_item_draft",
        content={
            "subject": "Review prototype",
            "details": "Check keyboard navigation.",
            "dueDate": "",
            "relatedRecord": "",
            "priority": "",
            "assignees": "",
        },
        created_by_part_id="msg_task",
    )
    assert draft.updated_at is not None
    revision = draft.updated_at.isoformat()
    content = {**draft.content, "dueDate": "2027-01-12", "relatedRecord": "Checkout", "assignees": "Maya"}
    await ArtifactService.update_artifact_content_for_user(
        draft.id, content, "msg_edit", user_id, expected_updated_at=revision
    )
    with pytest.raises(OptimisticLockError):
        await ArtifactService.update_artifact_content_for_user(
            draft.id, draft.content, "msg_stale", user_id, expected_updated_at=revision
        )
    saved = await ArtifactService.get_artifact(draft.id)
    assert saved is not None and saved.content == content
