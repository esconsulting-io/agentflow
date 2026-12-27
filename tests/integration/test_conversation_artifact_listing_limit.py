"""The conversation artifact listing pages in SQL: internal types never count toward ``limit``."""

from __future__ import annotations

import uuid

import pytest

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.type_names import APPROVAL_ARTIFACT_TYPE
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_database
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = canonical_test_user_id("artifact-listing-owner")


@pytest.mark.usefixtures("processing_tenant")
async def test_listed_conversation_artifacts_skip_internal_types_and_stop_at_limit() -> None:
    await bootstrap_tenant(await get_database())
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Listing")
    created = []
    for artifact_type, title in ((APPROVAL_ARTIFACT_TYPE, "internal"), ("report", "first"), ("report", "second")):
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation.id,
            artifact_type=artifact_type,
            content={"title": title, "content": title},
            created_by_part_id=f"part_{uuid.uuid4().hex}",
            validate_content=False,
        )
        created.append(artifact.id)

    first_page = await ArtifactService.list_listed_conversation_artifacts(conversation.id, limit=1)
    everything = await ArtifactService.list_listed_conversation_artifacts(conversation.id, limit=10)

    # The internal approval is filtered before LIMIT, so it never takes a slot from a listed artifact.
    assert [artifact.id for artifact in first_page] == [created[1]]
    assert [artifact.id for artifact in everything] == created[1:]


@pytest.mark.usefixtures("processing_tenant")
async def test_history_slats_expose_only_declared_actions_and_current_status_in_this_conversation() -> None:
    db = await get_database()
    await bootstrap_tenant(db)
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Review")
    other = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Other")
    ids = []
    for chat in (conversation, other):
        report = await ArtifactService.create_artifact(
            conversation_id=chat.id,
            artifact_type="report",
            content={"title": "Renewals", "content": "Private report body"},
            state={"downloaded": True, "viewed": False, "status_label": "Reviewed", "private_flag": True},
            created_by_part_id=f"part_{uuid.uuid4().hex}",
        )
        ids.append(report.id)
    assert await ArtifactReadStore(db).slat_metadata(conversation.id, set(ids)) == {
        (ids[0], "report"): {
            "title": "Renewals",
            "status_label": "Reviewed",
            "display_config": {"action_state": {"downloaded": True}},
        }
    }


@pytest.mark.usefixtures("processing_tenant")
async def test_slat_plan_counts_and_cancelled_generation_use_saved_state() -> None:
    db = await get_database()
    await bootstrap_tenant(db)
    chat = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Planning")
    plan = await ArtifactService.create_artifact(
        conversation_id=chat.id,
        artifact_type="draft_plan",
        content={
            "title": "Launch",
            "version": 1,
            "steps": [
                {"id": f"step_{i}", "order": i - 1, "content": "Private", "status": status}
                for i, status in enumerate(["completed", "in_progress", "pending"], 1)
            ],
        },
        state={"stream_status": "complete"},
        created_by_part_id=f"part_{uuid.uuid4().hex}",
    )
    report = await ArtifactService.create_artifact(
        conversation_id=chat.id,
        artifact_type="report",
        content={"title": "Recap", "content": "Summary"},
        state={"stream_status": "cancelled"},
        created_by_part_id=f"part_{uuid.uuid4().hex}",
    )
    assert await ArtifactReadStore(db).slat_metadata(chat.id, {plan.id, report.id}) == {
        (plan.id, "draft_plan"): {"title": "Launch", "display_config": {"plan_progress": {"completed": 1, "total": 3}}},
        (report.id, "report"): {"title": "Recap", "display_config": {"stream_status": "cancelled"}},
    }
