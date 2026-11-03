"""A sub-agent's artifacts stay drafts until its parent presents them (#1750 privacy, owner decisions 13-17).

Runs on a disposable bootstrapped tenant: the real artifact catalog, the production ``ArtifactService`` and
``ArtifactMiddleware`` presentation path, and the user-facing readers (artifact lists, the user library, the
conversation stream snapshot and the live event projection). Each execution is identified the way production
binds it: a persisted ``sub_agent_request`` row per delegated call and the agent call's authoring scope.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.endpoints.conversations import _build_conversation_stream_snapshot
from framework.artifacts.child_drafts import ArtifactAuthoringScope, artifact_authoring_scope
from framework.artifacts.json_contract import canonical_json_hash
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_async_session, get_database
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.approval_models import ApprovalRequest
from framework.models.executable import EventType
from framework.registry import tool_registry
from framework.services.artifact_draft_projection import LiveDraftWithholder
from framework.services.artifact_service import (
    ArtifactDraftConflictError,
    ArtifactPresentationContractError,
    ArtifactService,
)
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_part_id
from framework.services.execution_service import ExecutionService
from framework.streaming.artifact_middleware import ArtifactMiddleware
from framework.tools.runtime_context import build_tool_runtime_context
from scripts.sync_system_catalog import register_runtime_catalog_modules

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = "child-draft-owner"
_SECRET = "SECRET-DRAFT-BODY"


@dataclass(frozen=True)
class Calls:
    conversation_id: str
    root: ArtifactAuthoringScope
    child: ArtifactAuthoringScope
    grandchild: ArtifactAuthoringScope


@pytest_asyncio.fixture
async def calls(bootstrapped_tenant: str) -> Calls:
    register_runtime_catalog_modules()
    db = await get_database()
    bootstrap = await bootstrap_tenant(db)
    assert bootstrap.errors == []
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Drafts")
    suffix = uuid.uuid4().hex[:12]
    root, child, grandchild = f"call_root_{suffix}", f"call_child_{suffix}", f"call_grandchild_{suffix}"
    for seq, (call_id, parent_call_id) in enumerate(((child, root), (grandchild, child)), start=1):
        await ExecutionService.start_execution_part(
            call_id=call_id,
            conversation_id=conversation.id,
            tool_name="ResearchAgent",
            part_type="sub_agent_request",
            input_data={"message": "Draft it."},
            parent_call_id=parent_call_id,
            root_call_id=root,
            seq=seq,
            status="running",
        )

    def scope(call_id: str) -> ArtifactAuthoringScope:
        return ArtifactAuthoringScope(conversation_id=conversation.id, agent_call_id=call_id, root_call_id=root)

    return Calls(conversation.id, scope(root), scope(child), scope(grandchild))


async def _create_report(scope: ArtifactAuthoringScope, body: str = _SECRET):
    with artifact_authoring_scope(scope):
        return await ArtifactService.create_artifact_with_context(
            conversation_id=scope.conversation_id,
            artifact_type="report",
            content={"title": "Plan", "content": body},
            created_by_part_id=f"part_{scope.agent_call_id}",
            state={"stream_status": "complete"},
        )


async def _present(scope: ArtifactAuthoringScope, artifact_id: str) -> str:
    middleware = ArtifactMiddleware(
        scope.conversation_id,
        f"msg_{scope.agent_call_id}",
        expand_cache_refs=not scope.delegated,
        allowed_artifact_types={"report"},
        authoring_scope=scope,
    )
    return (
        await middleware.process_chunk(f'Here it is.\n\n<artifact ref="{artifact_id}" />\n') + await middleware.flush()
    )


async def _summary_event_count(artifact_id: str) -> int:
    async with get_async_session() as session:
        return await session.scalar(
            sa.text("SELECT count(*) FROM conversation_parts WHERE part_type = 'system_event' AND id LIKE :part_id"),
            {"part_id": f"%ctx_summary_{artifact_id}"},
        )


async def _user_visible_ids(conversation_id: str) -> set[str]:
    listed, total = await ArtifactService.list_artifacts_for_user(_OWNER, limit=200)
    by_conversation = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    assert total == len(listed)
    return {artifact.id for artifact in listed} | {artifact.id for artifact in by_conversation}


async def test_a_child_artifact_is_hidden_from_every_user_read_until_the_root_presents_it(calls: Calls) -> None:
    draft = await _create_report(calls.child)

    assert draft.draft is not None
    assert draft.draft.owner_call_id == calls.child.agent_call_id
    assert draft.draft.publisher_call_id is None
    assert await ArtifactService.get_artifact(draft.id) is None
    with artifact_authoring_scope(calls.root):
        assert await ArtifactService.get_artifact(draft.id) is None
    with artifact_authoring_scope(calls.child):
        assert (await ArtifactService.get_artifact(draft.id)).content["content"] == _SECRET
    assert draft.id not in await _user_visible_ids(calls.conversation_id)
    assert await _summary_event_count(draft.id) == 0

    output = await _present(calls.root, draft.id)

    assert f'id="{draft.id}"' in output
    published = await ArtifactService.get_artifact(draft.id)
    assert published is not None and published.draft is None
    assert published.content["content"] == _SECRET
    assert draft.id in await _user_visible_ids(calls.conversation_id)
    assert await _summary_event_count(draft.id) == 1


async def test_an_unpresented_draft_stays_hidden_and_kept_while_its_sibling_is_published(calls: Calls) -> None:
    presented = await _create_report(calls.child, "presented body")
    kept = await _create_report(calls.child, "kept body")

    await _present(calls.root, presented.id)

    assert await ArtifactService.get_artifact(presented.id) is not None
    assert await ArtifactService.get_artifact(kept.id) is None
    stored = await (await get_database()).get_artifact(kept.id)
    assert stored is not None and stored.draft is not None
    assert stored.content["content"] == "kept body"
    assert kept.id not in await _user_visible_ids(calls.conversation_id)


async def test_a_nested_draft_reaches_the_root_only_through_its_manager(calls: Calls) -> None:
    draft = await _create_report(calls.grandchild)
    assert draft.draft.publisher_call_id == calls.child.agent_call_id

    with pytest.raises(ArtifactPresentationContractError, match="did not delegate"):
        await _present(calls.root, draft.id)

    await _present(calls.child, draft.id)

    handed_up = await (await get_database()).get_artifact(draft.id)
    assert handed_up.draft is not None
    assert handed_up.draft.owner_call_id == calls.child.agent_call_id
    assert handed_up.draft.publisher_call_id is None
    assert draft.id not in await _user_visible_ids(calls.conversation_id)

    await _present(calls.root, draft.id)

    assert (await ArtifactService.get_artifact(draft.id)).draft is None
    assert draft.id in await _user_visible_ids(calls.conversation_id)


async def test_a_child_edit_of_a_published_artifact_updates_it_in_place_when_presented(calls: Calls) -> None:
    original = await _create_report(calls.root, "version one")
    assert original.draft is None

    with artifact_authoring_scope(calls.child):
        revision = await ArtifactService.update_artifact_content_state_with_context(
            original.id,
            {"title": "Plan", "content": "version two"},
            {"stream_status": "complete"},
            "part_child_edit",
            expected_content_hash=canonical_json_hash(original.content),
        )
        assert (await ArtifactService.get_artifact(original.id)).id == revision.id

    assert revision.id != original.id
    assert revision.draft.of_artifact_id == original.id
    assert revision.draft.base_content_hash == canonical_json_hash(original.content)
    assert (await ArtifactService.get_artifact(original.id)).content["content"] == "version one"
    assert revision.id not in await _user_visible_ids(calls.conversation_id)

    output = await _present(calls.root, revision.id)

    assert f'id="{original.id}"' in output
    assert f'id="{revision.id}"' not in output
    assert (await ArtifactService.get_artifact(original.id)).content["content"] == "version two"
    rebased = await (await get_database()).get_artifact(revision.id)
    assert rebased.draft.base_content_hash == canonical_json_hash({"title": "Plan", "content": "version two"})
    assert await ArtifactService.get_artifact(revision.id) is None


async def test_presenting_a_child_revision_after_the_user_edited_the_artifact_is_a_conflict(calls: Calls) -> None:
    original = await _create_report(calls.root, "version one")
    with artifact_authoring_scope(calls.child):
        revision = await ArtifactService.update_artifact_content_state_with_context(
            original.id,
            {"title": "Plan", "content": "child version"},
            {"stream_status": "complete"},
            "part_child_edit",
        )
    user_edit = await ArtifactService.update_artifact_content_for_user(
        original.id,
        {"title": "Plan", "content": "user version"},
        "part_user_edit",
        _OWNER,
    )
    assert user_edit is not None

    with pytest.raises(ArtifactDraftConflictError, match="was not overwritten"):
        await _present(calls.root, revision.id)

    assert (await ArtifactService.get_artifact(original.id)).content["content"] == "user version"
    assert (await (await get_database()).get_artifact(revision.id)).content["content"] == "child version"


async def test_an_approval_requested_by_a_child_stays_visible(calls: Calls) -> None:
    request = ApprovalRequest(
        tool_id="delete_wiki",
        tool_name="delete_wiki",
        arguments={"path": "a"},
        conversation_id=calls.conversation_id,
        call_id=f"call_tool_{uuid.uuid4().hex[:8]}",
    )
    with artifact_authoring_scope(calls.child):
        approval = await ArtifactService.create_approval_artifact(request)

    assert approval is not None and approval.draft is None
    assert (await ArtifactService.get_artifact(approval.id)).id == approval.id


async def test_user_visible_rows_and_live_events_carry_only_the_draft_placeholder(calls: Calls) -> None:
    draft = await _create_report(calls.child)
    tool_call = f"call_tool_{uuid.uuid4().hex[:12]}"
    result = {"saved": True, "artifact_ids": [draft.id], "artifact_type": "report", "preview": {"text": _SECRET}}
    await ExecutionService.start_execution_part(
        call_id=tool_call,
        conversation_id=calls.conversation_id,
        tool_name="create_artifact",
        part_type="tool_request",
        input_data={"artifact_type": "report", "content": {"title": "Plan", "content": _SECRET}},
        parent_call_id=calls.child.agent_call_id,
        root_call_id=calls.root.agent_call_id,
        seq=10,
        status="running",
    )
    await ExecutionService.record_agent_text_segment(
        conversation_id=calls.conversation_id,
        call_id=calls.child.agent_call_id,
        parent_call_id=calls.child.agent_call_id,
        root_call_id=calls.root.agent_call_id,
        content=f'Done.\n\n<artifact-marker type="report" id="{draft.id}" stream_status="complete" '
        'has_renderable_payload="true" />',
        seq=11,
    )
    await ExecutionService.complete_execution_part(
        build_execution_part_id(calls.conversation_id, tool_call), output_data=result
    )

    snapshot = await _build_conversation_stream_snapshot(calls.conversation_id, _OWNER)

    serialized = json.dumps(snapshot, default=str)
    assert _SECRET not in serialized
    assert draft.id not in serialized
    assert '"type": "artifact_draft"' in serialized
    assert '"label": "Report"' in serialized

    withholder = LiveDraftWithholder()
    event = {
        "type": "end",
        "call_id": tool_call,
        "parent_call_id": calls.child.agent_call_id,
        "content": {"result": result},
        "metadata": None,
    }
    projected = await withholder.project(event)
    assert projected["content"] == {"result": {"type": "artifact_draft", "artifact_type": "report", "label": "Report"}}

    await _present(calls.root, draft.id)

    assert await withholder.project(event) == event
    published_snapshot = json.dumps(await _build_conversation_stream_snapshot(calls.conversation_id, _OWNER))
    assert draft.id in published_snapshot


async def test_root_tool_writes_publish_directly(calls: Calls) -> None:
    artifact = await _create_report(calls.root)

    assert artifact.draft is None
    assert await ArtifactService.get_artifact(artifact.id) is not None
    assert await _summary_event_count(artifact.id) == 1


async def test_a_child_tool_streams_the_draft_placeholder_and_returns_the_draft_to_its_parent(
    calls: Calls, bootstrapped_tenant: str
) -> None:
    db = await get_database()
    main_agent = next(agent for agent in await db.list_agents(limit=None) if agent.name == "MainAgent")
    runtime = build_tool_runtime_context(
        call_id=f"call_tool_{uuid.uuid4().hex[:12]}",
        parent_call_id=calls.child.agent_call_id,
        root_call_id=calls.root.agent_call_id,
        conversation_id=calls.conversation_id,
        message_id=f"msg_{uuid.uuid4().hex[:12]}",
        agent_id=main_agent.id,
        tenant_id=bootstrapped_tenant,
        user_id=_OWNER,
        request_context=RuntimeContext(agent_invocation_mode=AgentInvocationMode.DELEGATED, interactive_client=True),
    )
    tool = tool_registry.get_tool("create_artifact")

    events = [
        event
        async for event in tool.run(
            {"artifact_type": "report", "content": {"title": "Plan", "content": _SECRET}}, runtime=runtime
        )
    ]

    assert [event.content for event in events if event.type == EventType.ERROR] == []
    live = [
        event.content
        for event in events
        if event.type == EventType.DELTA and event.metadata.additional_data.get("live_output")
    ]
    assert live == [{"type": "artifact_draft", "artifact_type": "report", "label": "Report"}]
    (end,) = [event for event in events if event.type == EventType.END]
    (artifact_id,) = end.content["result"]["artifact_ids"]
    stored = await db.get_artifact(artifact_id)
    assert stored.draft.owner_call_id == calls.child.agent_call_id
    projected_end = await LiveDraftWithholder().project(
        {"type": "end", "parent_call_id": calls.child.agent_call_id, "content": end.content, "metadata": None}
    )
    assert projected_end["content"]["result"] == {
        "type": "artifact_draft",
        "artifact_type": "report",
        "label": "Report",
    }
    assert _SECRET not in json.dumps(projected_end)
