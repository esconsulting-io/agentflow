"""Real-DB coverage for discarding a tool draft from its review panel."""

from __future__ import annotations

import os

import pytest

from agentflow_core.artifacts.artifact_review_markers import review_marker_id
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.base import ConversationData
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

_DISCARDED_AT = "2026-09-06T12:00:00+00:00"


async def test_discarding_a_tool_draft_resolves_its_needs_review_marker() -> None:
    set_current_tenant(os.environ["TENANT"])
    db = await get_database()
    owner_id = RealTestDataFactory.create_unique_id("tool_draft_owner")
    conversation_id = RealTestDataFactory.create_unique_id("conv_tool_draft")
    now = utc_now_aware()
    try:
        await ConversationStore(db).create_conversation(
            ConversationData(
                id=conversation_id,
                origin_type="user_chat",
                owner_user_id=owner_id,
                title="Tool draft discard",
                created_at=now,
                updated_at=now,
            ),
            current_principal=get_auth_principal,
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="draft_tool",
            content=MINIMAL_CONTENT_BY_TYPE["draft_tool"],
            created_by_part_id="call_tool_draft",
            state={"stream_status": "complete"},
        )
        marker_id = review_marker_id(conversation_id, artifact.id)
        assert (await ConversationMarkerStore(db).get_conversation_marker(marker_id)).state == "active"

        updated, action_events, projected = await ArtifactService.update_artifact_state_for_user_with_action_events(
            artifact.id,
            {"discarded": True, "discarded_at": _DISCARDED_AT},
            owner_id,
        )

        assert updated is not None
        assert updated.state["discarded"] is True
        assert updated.state["discarded_at"] == _DISCARDED_AT
        assert updated.state["created"] is False
        assert [event["extra_metadata"]["artifact_action"] for event in action_events] == ["discarded"]
        assert projected is not None
        assert projected.state == "resolved"
        assert (await ConversationMarkerStore(db).get_conversation_marker(marker_id)).state == "resolved"
    finally:
        await ConversationStore(db).delete_conversation(conversation_id)
        await close_database()
