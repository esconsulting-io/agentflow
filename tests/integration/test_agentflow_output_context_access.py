"""Conversation read access for ``agentflow`` output context refs, against a real tenant database.

The owner of a conversation resolves its artifacts through both ref types. Another user in the same tenant without
access gets the same ``not_found`` outcome a missing conversation gets, and no artifact content. A bare artifact id is
rejected at the request boundary.
"""

from __future__ import annotations

import uuid

from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest
from framework.artifacts.artifact_service import ArtifactService
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.discovery import import_context_modules
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import clear_context
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import get_database, tenant_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = canonical_test_user_id("agentflow-output-owner")
_OTHER = canonical_test_user_id("agentflow-output-other")


async def _resolve_as(tenant: str, user_id: str, refs: list[dict[str, str]]):
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=user_id)
    try:
        async with tenant_context(tenant):
            return await resolve_entities(refs, db=await get_database())
    finally:
        clear_context()


async def test_only_a_conversation_reader_resolves_agentflow_output_refs(bootstrapped_tenant: str) -> None:
    assert import_context_modules().failed_modules == {}
    await bootstrap_tenant(await get_database())
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Prior step")
    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation.id,
        artifact_type="report",
        content={"title": "Pipeline review", "content": "Confidential pipeline body"},
        created_by_part_id=f"part_{uuid.uuid4().hex}",
        validate_content=False,
    )
    missing_conversation_id = f"conv_{uuid.uuid4().hex[:12]}"
    refs = [
        {"ref_system": "agentflow", "ref_type": "agentflow_conversation", "ref_id": conversation.id},
        {"ref_system": "agentflow", "ref_type": "agentflow_artifact", "ref_id": f"{conversation.id}::{artifact.id}"},
    ]

    owner = await _resolve_as(bootstrapped_tenant, _OWNER, refs)
    assert [entity.id for entity in owner.entities] == [artifact.id, artifact.id]
    assert all("Confidential pipeline body" in entity.content for entity in owner.entities)
    assert owner.unavailable == []

    other = await _resolve_as(bootstrapped_tenant, _OTHER, refs)
    missing = await _resolve_as(
        bootstrapped_tenant,
        _OTHER,
        [
            {"ref_system": "agentflow", "ref_type": "agentflow_conversation", "ref_id": missing_conversation_id},
            {
                "ref_system": "agentflow",
                "ref_type": "agentflow_artifact",
                "ref_id": f"{missing_conversation_id}::{artifact.id}",
            },
        ],
    )
    assert other.entities == []
    assert [entry.reason for entry in other.unavailable] == ["not_found", "not_found"]
    assert missing.entities == []
    assert [entry.reason for entry in missing.unavailable] == ["not_found", "not_found"]


def test_bare_agentflow_artifact_id_is_rejected_at_the_request_boundary() -> None:
    with pytest.raises(ValidationError, match="'<conversation_id>::<artifact_id>'"):
        BaseAgentRequest(
            message="Use the prior step",
            context_refs=[{"ref_system": "agentflow", "ref_type": "agentflow_artifact", "ref_id": "art_bare"}],
        )
