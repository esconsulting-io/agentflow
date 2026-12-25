"""The conversation artifact listing pages in SQL: internal types never count toward ``limit``."""

from __future__ import annotations

import uuid

import pytest

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.type_names import APPROVAL_ARTIFACT_TYPE
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.conversation_management.conversation_service import ConversationService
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
