"""A sub-agent's artifacts stay drafts until its parent presents them (#1750 privacy, owner decisions 13-17).

Runs on a disposable bootstrapped tenant: the real artifact catalog, the production ``ArtifactService`` and
``ArtifactMiddleware`` presentation path, and the user-facing readers (artifact lists, the user library, the
conversation stream snapshot and the live event projection). Each execution is identified the way production
binds it: a persisted ``sub_agent_request`` row per delegated call and the agent call's authoring scope.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
import json
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import conversations as conversation_endpoints
from agentflow_core.app.endpoints.conversation_stream_projection import snapshot_or_update_event
from agentflow_core.app.endpoints.conversation_streams import _build_conversation_stream_snapshot
from agentflow_core.artifact_authoring import ArtifactAuthoringScope, artifact_authoring_scope
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.artifacts.child_drafts import artifact_draft_placeholder
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.writer import ArtifactDraftConflictError, ArtifactPresentationContractError
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY, build_execution_part_id
from agentflow_core.models.approval_models import ApprovalRequest
from agentflow_core.models.executable import Event, EventType
from agentflow_core.request_capture import _redacted_canonical_bytes, _sha256
from agentflow_core.request_snapshots.llm_request_snapshot_service import get_request_snapshot
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.streaming.artifact_draft_projection import (
    LiveDraftWithholder,
    load_artifact_privacy_context,
    withhold_drafts_from_parts,
)
from agentflow_core.streaming.artifact_middleware import ArtifactMiddleware
from agentflow_core.streaming.event_json import event_to_public_dict
from agentflow_core.streaming.response import create_sse_response
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.workers.outbox_handlers import _record_llm_request_snapshot
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.request_snapshot_payloads import compress_b64
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = canonical_test_user_id("child-draft-owner")
_SECRET = "SECRET-DRAFT-BODY"


@dataclass(frozen=True)
class Calls:
    conversation_id: str
    root: ArtifactAuthoringScope
    child: ArtifactAuthoringScope
    grandchild: ArtifactAuthoringScope


@pytest_asyncio.fixture
async def calls(bootstrapped_tenant: str) -> AsyncIterator[Calls]:
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Drafts")
    suffix = uuid.uuid4().hex[:12]
    root, child, grandchild = f"call_root_{suffix}", f"call_child_{suffix}", f"call_grandchild_{suffix}"
    run = await ConversationService.create_run(conversation_id=conversation.id, root_call_id=root, user_id=_OWNER)
    async with hold_root_turn(tenant_id=bootstrapped_tenant, conversation_id=conversation.id, run_id=run.id) as lease:
        with bind_root_turn(lease):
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

            yield Calls(conversation.id, scope(root), scope(child), scope(grandchild))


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


async def _assert_diagnostic_visibility(
    calls: Calls,
    tenant_name: str,
    artifact_id: str,
    provider_content: str,
    *,
    withheld: bool,
    actual_tool_call_id: str | None = None,
) -> None:
    """Persist real provider input, then exercise the authenticated public diagnostic routes."""
    call_id = calls.child.agent_call_id
    usage_event_key = f"usage_privacy_{uuid.uuid4().hex}"
    tool_call_id = actual_tool_call_id if actual_tool_call_id is not None else f"{call_id}_cached_result"
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": "get_cached_result", "arguments": json.dumps({"cache_id": artifact_id})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": tool_call_id, "content": provider_content},
    ]
    system_bytes = _redacted_canonical_bytes([])
    message_bytes = _redacted_canonical_bytes(messages)
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "INSERT INTO llm_usage_events (tenant_name, principal_type, provider, model_name, pricing_version, "
                "usage_event_key, call_id, conversation_id, success, "
                + CANONICAL_USAGE_COLUMNS_SQL
                + ") VALUES (:tenant_name, 'human', 'openai', 'openai/gpt-5.4', 'test-pricing', "
                ":usage_event_key, :call_id, :conversation_id, true, " + CANONICAL_USAGE_VALUES_SQL + ")"
            ),
            {
                "tenant_name": tenant_name,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "conversation_id": calls.conversation_id,
                **canonical_usage_params(tenant_name=tenant_name, created_at=None),
            },
        )
        await _record_llm_request_snapshot(
            {
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "system_hash": _sha256(system_bytes).hex(),
                "system_blob_b64": compress_b64(system_bytes),
                "system_byte_size": len(system_bytes),
                "messages_hash": _sha256(message_bytes).hex(),
                "messages_blob_b64": compress_b64(message_bytes),
                "messages_byte_size": len(message_bytes),
                "params": {"model": "openai/gpt-5.4"},
                "history_scope": "delegated",
            },
            session=session,
        )
        await session.commit()
    stored = await get_request_snapshot(call_id)
    assert stored.request_messages == messages
    original_hash = stored.messages_hash
    principal = authenticated_principal_fixture(
        user_id=_OWNER, tenant_name=tenant_name, token_scopes=("agentflow:conversations:debug",)
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(conversation_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        prefix = f"/api/v1/conversations/{calls.conversation_id}"
        for query in ({}, {"usage_event_key": usage_event_key}):
            response = await client.get(f"{prefix}/calls/{call_id}/request-snapshot", params=query)
            if withheld:
                assert response.status_code == 403
                assert response.json()["detail"]["code"] == "artifact_private_snapshot_withheld"
            else:
                assert response.status_code == 200, response.text
                assert response.json()["snapshot"]["request_messages"] == messages
        for suffix in ("trace", "llm-format", "timeline"):
            response = await client.get(f"{prefix}/{suffix}")
            assert response.status_code == 200, response.text
            assert _SECRET not in response.text
            if suffix == "trace":
                call = next(call for call in response.json()["calls"] if call["usage_event_key"] == usage_event_key)
                # The trace describes the request without its content, so a private payload is never in it.
                assert call["request_snapshot_metadata"]["messages_hash"] == stored.messages_hash
                assert call["request_snapshot_metadata"]["has_request_messages"] is True
    retained = await get_request_snapshot(call_id)
    assert retained.request_messages == messages
    assert retained.messages_hash == original_hash


@pytest.mark.protected_behavior("security-0025")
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


async def test_user_reads_keep_structured_tool_data_that_reuses_artifact_field_names(calls: Calls) -> None:
    """Fails when tool JSON whose artifact-named fields hold objects or lists breaks the user-visible projection
    or is withheld, or when the draft it names stops being withheld."""
    draft = await _create_report(calls.child)
    document = {"resourceType": "DocumentReference", "type": {"text": "Progress note"}}
    lookup = {"artifact_id": {"system": "ehr", "value": "note-7"}, "artifact_ids": [{"system": "ehr"}]}
    await ExecutionService.complete_execution_part(
        build_execution_part_id(calls.conversation_id, calls.child.agent_call_id),
        output_data={
            "document": document,
            "lookup": lookup,
            "draft": {"artifact_id": draft.id, "content": _SECRET},
            "snapshot": {"artifact_id": "art_earlier_child_revision", "content": _SECRET},
        },
    )
    lookup_call_id = f"call_lookup_{uuid.uuid4().hex[:12]}"
    await ExecutionService.start_execution_part(
        call_id=lookup_call_id,
        conversation_id=calls.conversation_id,
        tool_name="execute_sql",
        part_type="tool_request",
        input_data={"query": "select notes"},
        parent_call_id=calls.root.agent_call_id,
        root_call_id=calls.root.agent_call_id,
        seq=10,
        status="running",
    )
    await ExecutionService.complete_execution_part(
        build_execution_part_id(calls.conversation_id, lookup_call_id), output_data=lookup
    )
    snapshot = json.dumps(
        snapshot_or_update_event(
            "conversation_snapshot",
            calls.conversation_id,
            await _build_conversation_stream_snapshot(calls.conversation_id, _OWNER),
        ),
        default=str,
    )
    public = withhold_drafts_from_parts(
        await ConversationService.get_conversation_parts(calls.conversation_id),
        await load_artifact_privacy_context(calls.conversation_id),
    )

    assert _SECRET not in snapshot and draft.id not in snapshot
    outputs = {part.call_id: part.output_data for part in public if part.part_type.endswith("_response")}
    assert outputs[calls.child.agent_call_id] == {
        "document": document,
        "lookup": lookup,
        "draft": artifact_draft_placeholder(None),
        "snapshot": artifact_draft_placeholder(None),
    }
    assert outputs[lookup_call_id] == lookup


@pytest.mark.protected_behavior("security-0030")
async def test_conversation_messages_withhold_historical_child_snapshot_and_keep_published_root_item(
    calls: Calls, bootstrapped_tenant: str
) -> None:
    artifact = await _create_report(calls.child)
    await _present(calls.root, artifact.id)
    historical_snapshot = json.dumps(
        {"id": artifact.id, "artifact_type": "report", "content": {"title": "Plan", "content": _SECRET}}
    )
    await ExecutionService.record_agent_text_segment(
        conversation_id=calls.conversation_id,
        call_id=calls.child.agent_call_id,
        parent_call_id=None,
        root_call_id=calls.root.agent_call_id,
        content=historical_snapshot,
        seq=20,
    )
    published_root_item = f'Published report: <artifact ref="{artifact.id}" />'
    await ExecutionService.record_agent_text_segment(
        conversation_id=calls.conversation_id,
        call_id=calls.root.agent_call_id,
        parent_call_id=None,
        root_call_id=calls.root.agent_call_id,
        content=published_root_item,
        seq=21,
    )

    principal = authenticated_principal_fixture(user_id=_OWNER, tenant_name=bootstrapped_tenant)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(conversation_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/conversations/{calls.conversation_id}/messages")

    assert response.status_code == 200, response.text
    messages = response.json()["messages"]
    contents = [message["content"] for message in messages]
    assert published_root_item in contents
    projected_snapshot = next(content for content in contents if "artifact_draft" in content)
    assert artifact.id not in projected_snapshot
    assert _SECRET not in response.text


@pytest.mark.protected_behavior("security-0029")
async def test_an_unpresented_draft_stays_hidden_and_kept_while_its_sibling_is_published(calls: Calls) -> None:
    presented = await _create_report(calls.child, "presented body")
    kept = await _create_report(calls.child, "kept body")

    await _present(calls.root, presented.id)

    assert await ArtifactService.get_artifact(presented.id) is not None
    assert await ArtifactService.get_artifact(kept.id) is None
    stored = await ArtifactReadStore(await get_database()).get_artifact(kept.id)
    assert stored is not None and stored.draft is not None
    assert stored.content["content"] == "kept body"
    assert kept.id not in await _user_visible_ids(calls.conversation_id)


@pytest.mark.protected_behavior("security-0027")
async def test_a_nested_draft_reaches_the_root_only_through_its_manager(calls: Calls) -> None:
    draft = await _create_report(calls.grandchild)
    assert draft.draft.publisher_call_id == calls.child.agent_call_id

    with pytest.raises(ArtifactPresentationContractError, match="did not delegate"):
        await _present(calls.root, draft.id)

    await _present(calls.child, draft.id)

    handed_up = await ArtifactReadStore(await get_database()).get_artifact(draft.id)
    assert handed_up.draft is not None
    assert handed_up.draft.owner_call_id == calls.child.agent_call_id
    assert handed_up.draft.publisher_call_id is None
    assert draft.id not in await _user_visible_ids(calls.conversation_id)

    await _present(calls.root, draft.id)

    assert (await ArtifactService.get_artifact(draft.id)).draft is None
    assert draft.id in await _user_visible_ids(calls.conversation_id)


@pytest.mark.protected_behavior("security-0026")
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
    rebased = await ArtifactReadStore(await get_database()).get_artifact(revision.id)
    assert rebased.draft.base_content_hash == canonical_json_hash({"title": "Plan", "content": "version two"})
    assert await ArtifactService.get_artifact(revision.id) is None


@pytest.mark.protected_behavior("security-0032")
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
    assert (await ArtifactReadStore(await get_database()).get_artifact(revision.id)).content[
        "content"
    ] == "child version"


@pytest.mark.protected_behavior("security-0031")
@pytest.mark.parametrize(
    ("kind", "change"),
    [("new", "content"), ("new", "state"), ("revision", "content"), ("revision", "state"), ("nested", "owner")],
)
async def test_presentation_rejects_a_draft_changed_after_selection(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, kind: str, change: str
) -> None:
    db = await get_database()
    original = await _create_report(calls.root, "published") if kind == "revision" else None
    author = calls.grandchild if kind == "nested" else calls.child
    presenter = calls.child if kind == "nested" else calls.root
    if original is not None:
        with artifact_authoring_scope(author):
            selected = await ArtifactService.update_artifact_content_state_with_context(
                original.id, {"title": "Plan", "content": "selected"}, {"stream_status": "complete"}, "part_selected"
            )
    else:
        selected = await _create_report(author, "selected")
    assert selected is not None
    if change == "state":
        with artifact_authoring_scope(author):
            selected = await ArtifactService.update_artifact_content_state_with_context(
                selected.id, selected.content, {"review_value": 1}, "part_selected_state"
            )
        assert selected is not None
    target_id = original.id if original is not None else selected.id
    events_before = await _summary_event_count(target_id)
    method_name = {
        "new": "publish_artifact_draft",
        "revision": "update_artifact_content_state_with_system_events",
        "nested": "promote_artifact_draft",
    }[kind]
    persist = getattr(ArtifactStore, method_name)
    changed = False

    async def change_after_selection(*args, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            if change == "owner":
                # A real first handoff wins before the stale second presentation reaches its lock.
                await persist(*args, **kwargs)
            else:
                with artifact_authoring_scope(author):
                    await ArtifactService.update_artifact_content_state_with_context(
                        selected.id,
                        {"title": "Plan", "content": "concurrent"} if change == "content" else selected.content,
                        {"review_value": True} if change == "state" else selected.state,
                        "part_concurrent",
                    )
        return await persist(*args, **kwargs)

    monkeypatch.setattr(ArtifactStore, method_name, change_after_selection)
    with pytest.raises(ArtifactDraftConflictError, match="selected draft"):
        await ArtifactService.present_artifact(selected.id, presenter=presenter)

    current = await ArtifactReadStore(db).get_artifact(selected.id)
    assert current is not None and current.draft is not None
    assert await _summary_event_count(target_id) == events_before
    if original is not None:
        published = await ArtifactReadStore(db).get_artifact(original.id)
        assert published.content == original.content and published.state == original.state
        assert current.draft.base_content_hash == selected.draft.base_content_hash
    if change == "owner":
        assert current.draft.owner_call_id == presenter.agent_call_id
    elif change == "content":
        assert current.content["content"] == "concurrent"
    else:
        assert current.state["review_value"] is True


@pytest.mark.protected_behavior("security-0035")
@pytest.mark.parametrize("state_only", [False, True])
async def test_selected_unchanged_revision_publishes_content_and_state(calls: Calls, state_only: bool) -> None:
    original = await _create_report(calls.root, "published")
    original = await ArtifactService.update_artifact_content_state_with_context(
        original.id, original.content, {"review_value": True}, "part_original_state"
    )
    assert original is not None and original.state["review_value"] is True
    content = original.content if state_only else {"title": "Plan", "content": "selected"}
    with artifact_authoring_scope(calls.child):
        revision = await ArtifactService.update_artifact_content_state_with_context(
            original.id, content, {"review_value": 1}, "part_selected"
        )
    assert revision is not None
    assert await ArtifactService.present_artifact(revision.id, presenter=calls.root) == original.id
    published = await ArtifactReadStore(await get_database()).get_artifact(original.id)
    assert published.content == content
    assert type(published.state["review_value"]) is int
    assert published.state["review_value"] == 1


@pytest.mark.protected_behavior("security-0028")
async def test_an_approval_requested_by_a_child_stays_visible(calls: Calls) -> None:
    request = ApprovalRequest(
        tool_id="create_artifact",
        tool_name="create_artifact",
        user_id=_OWNER,
        arguments={"artifact_type": "report", "content": {"title": "Plan", "content": _SECRET}},
        conversation_id=calls.conversation_id,
        call_id=f"call_tool_{uuid.uuid4().hex[:8]}",
    )
    with artifact_authoring_scope(calls.child):
        approval = await ArtifactService.create_approval_artifact(request)
        event = Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id=request.call_id,
            parent_call_id=calls.child.agent_call_id,
            root_call_id=calls.root.agent_call_id,
            content=request.model_dump(mode="json"),
            seq=10,
        )

    assert approval is not None and approval.draft is None
    assert (await ArtifactService.get_artifact(approval.id)).id == approval.id
    assert event_to_public_dict(event)["content"] == request.model_dump(mode="json")


@pytest.mark.protected_behavior("security-0037")
async def test_user_visible_rows_and_live_events_carry_only_the_draft_placeholder(
    calls: Calls, bootstrapped_tenant: str
) -> None:
    await ExecutionService.record_agent_text_segment(
        call_id=calls.root.agent_call_id,
        conversation_id=calls.conversation_id,
        parent_call_id=None,
        root_call_id=calls.root.agent_call_id,
        content="Inspecting the delegated drafts.",
        seq=0,
    )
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
        build_execution_part_id(calls.conversation_id, tool_call),
        output_data=result,
        extra_metadata={CACHED_TOOL_RESULT_KEY: {"summary": result}},
    )
    await ExecutionService.complete_execution_part(
        build_execution_part_id(calls.conversation_id, calls.grandchild.agent_call_id),
        output_data={"result": "Ordinary child answer", "artifact_ids": []},
    )
    await ExecutionService.complete_execution_part(
        build_execution_part_id(calls.conversation_id, calls.child.agent_call_id),
        output_data={"result": "Private result", "artifact_ids": [draft.id]},
    )

    snapshot = snapshot_or_update_event(
        "conversation_snapshot",
        calls.conversation_id,
        await _build_conversation_stream_snapshot(calls.conversation_id, _OWNER),
    )["content"]

    serialized = json.dumps(snapshot, default=str)
    assert _SECRET not in serialized
    assert draft.id not in serialized
    assert '"type": "artifact_draft"' in serialized
    assert '"label": "Report"' in serialized
    ends = {
        event["call_id"]: event["content"]
        for message in snapshot["messages"]
        for event in message.get("unifiedEvents", [])
        if event["type"] == "end"
    }
    assert ends[calls.child.agent_call_id] == {
        "result": {"type": "artifact_draft", "artifact_type": None, "label": None}
    }
    assert ends[calls.grandchild.agent_call_id]["result"] == "Ordinary child answer"

    withholder = LiveDraftWithholder()
    with artifact_authoring_scope(calls.child):
        queued_event = Event.end(
            call_id=tool_call,
            parent_call_id=calls.child.agent_call_id,
            root_call_id=calls.root.agent_call_id,
            result=result,
            seq=12,
        )
        historical_body = {"id": draft.id, "artifact_type": "report", "content": {"text": _SECRET}}
        queued_event = replace(
            queued_event,
            content={
                **queued_event.content,
                "encoded": json.dumps(historical_body),
                "legacy_tuple": (historical_body,),
            },
        )
    projected = await withholder.project(event_to_public_dict(queued_event))
    placeholder = {"type": "artifact_draft", "artifact_type": "report", "label": "Report"}
    assert projected["content"] == {
        "result": placeholder,
        "encoded": json.dumps(placeholder),
        "legacy_tuple": [placeholder],
    }
    assert _SECRET not in json.dumps(projected)

    with artifact_authoring_scope(calls.child):
        await ArtifactService.update_artifact_content_state_with_context(
            draft.id,
            {"title": "Plan", "content": "SELECTED-PUBLIC-BODY"},
            {"stream_status": "complete"},
            "part_selected_revision",
        )
    await _present(calls.root, draft.id)

    assert await withholder.project(event_to_public_dict(queued_event)) == projected
    published_snapshot = json.dumps(
        snapshot_or_update_event(
            "conversation_snapshot",
            calls.conversation_id,
            await _build_conversation_stream_snapshot(calls.conversation_id, _OWNER),
        )
    )
    assert draft.id in published_snapshot
    assert _SECRET not in published_snapshot
    assert (await ArtifactService.get_artifact(draft.id)).content["content"] == "SELECTED-PUBLIC-BODY"

    # A cached summary omits output_data; a limited request-only page also lacks the producer counterpart.
    limited = await ConversationService.get_conversation_parts(
        calls.conversation_id, part_type="tool_request", limit=1, omit_summarized_tool_output=True
    )
    privacy = await load_artifact_privacy_context(calls.conversation_id, call_ids=[tool_call])
    assert limited[0].output_data is None
    assert _SECRET not in json.dumps(
        [part.model_dump(mode="json") for part in withhold_drafts_from_parts(limited, privacy)]
    )
    summarized = await ConversationService.get_conversation_parts(
        calls.conversation_id, part_type="tool_response", limit=1, omit_summarized_tool_output=True
    )
    assert summarized[0].output_data is None
    assert _SECRET not in json.dumps(
        [part.model_dump(mode="json") for part in withhold_drafts_from_parts(summarized, privacy)]
    )

    # The original event survives queueing/replacement; serialization runs after publication in the root scope.
    async def queued_events():
        yield replace(queued_event)

    with artifact_authoring_scope(calls.root):
        response = create_sse_response(queued_events(), cancel_on_disconnect=True)
        frames = [frame async for frame in response.body_iterator]
    wire = "".join(frame.decode() if isinstance(frame, bytes) else frame for frame in frames)
    assert _SECRET not in wire
    assert '"artifact_draft"' in wire

    await _assert_diagnostic_visibility(calls, bootstrapped_tenant, draft.id, json.dumps(result), withheld=True)
    await _assert_diagnostic_visibility(
        calls, bootstrapped_tenant, draft.id, f'<artifact ref="{draft.id}" />', withheld=False
    )


@pytest.mark.protected_behavior("security-0034")
async def test_root_tool_writes_publish_directly(calls: Calls) -> None:
    artifact = await _create_report(calls.root)

    assert artifact.draft is None
    assert await ArtifactService.get_artifact(artifact.id) is not None
    assert await _summary_event_count(artifact.id) == 1


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("revision", [False, True])
async def test_a_private_response_selects_child_artifacts_without_publishing_them(
    calls: Calls, accepted: bool, revision: bool
) -> None:
    original = await _create_report(calls.root, "published") if revision else None
    if original is not None:
        with artifact_authoring_scope(calls.child):
            draft = await ArtifactService.update_artifact_content_state_with_context(
                original.id, {"title": "Plan", "content": _SECRET}, {"stream_status": "complete"}, "part_child_edit"
            )
    else:
        draft = await _create_report(calls.child)
    assert draft is not None
    scope = replace(calls.root, defer_publication=True)
    middleware = ArtifactMiddleware(
        calls.conversation_id,
        "msg_private_selection",
        allowed_artifact_types={"report"},
        authoring_scope=scope,
    )
    marker = await middleware.process_chunk(f'<artifact ref="{draft.id}" />') + await middleware.flush()
    assert (original.id if original is not None else draft.id) in marker
    assert await ArtifactService.get_artifact(draft.id) is None
    if original is not None:
        assert (await ArtifactService.get_artifact(original.id)).content["content"] == "published"
    with pytest.raises(ValueError, match="only after the candidate is accepted"):
        await ArtifactService.present_artifact(draft.id, presenter=scope)
    (selected,) = middleware.artifact_publications
    with pytest.raises(ValueError, match="only after the candidate is accepted"):
        await ArtifactService.publish_selected_artifact(selected, presenter=scope)
    if accepted:
        published_id = await ArtifactService.publish_selected_artifact(selected, presenter=calls.root)
        assert published_id == (original.id if original is not None else draft.id)
        assert (await ArtifactService.get_artifact(published_id)).content["content"] == _SECRET
    else:
        assert await ArtifactService.get_artifact(draft.id) is None
        if original is not None:
            assert (await ArtifactService.get_artifact(original.id)).content["content"] == "published"


@pytest.mark.parametrize("change", ["published_base", "selected_content", "selected_state"])
async def test_a_private_root_revision_cannot_overwrite_a_change_made_during_review(calls: Calls, change: str) -> None:
    original = await _create_report(calls.root, "published")
    private = replace(calls.root, defer_publication=True)
    with artifact_authoring_scope(private):
        selected = await ArtifactService.update_artifact_content_state_with_context(
            original.id, {"title": "Plan", "content": _SECRET}, {"stream_status": "complete"}, "part_proposal"
        )
    assert selected is not None
    if change == "published_base":
        await ArtifactService.update_artifact_content_for_user(
            original.id, {"title": "Plan", "content": "user edit"}, "part_user", _OWNER
        )
    else:
        with artifact_authoring_scope(private):
            await ArtifactService.update_artifact_content_state_with_context(
                selected.id,
                {"title": "Plan", "content": "later draft"} if change == "selected_content" else selected.content,
                {"stream_status": "error"} if change == "selected_state" else selected.state,
                "part_later_edit",
            )
    with pytest.raises(ArtifactDraftConflictError, match="was not overwritten"):
        await ArtifactService.publish_selected_artifact(selected, presenter=calls.root)
    assert (await ArtifactService.get_artifact(original.id)).content["content"] == (
        "user edit" if change == "published_base" else "published"
    )
    assert await ArtifactService.get_artifact(selected.id) is None


@pytest.mark.protected_behavior("security-0036")
@pytest.mark.parametrize("delegated", [False, True])
async def test_tool_artifact_visibility_follows_the_actual_owner_not_a_nonnull_parent(
    calls: Calls, bootstrapped_tenant: str, delegated: bool
) -> None:
    db = await get_database()
    main_agent = next(
        agent for agent in await AgentCatalogStore(db).list_agents(limit=None) if agent.name == "MainAgent"
    )
    runtime = build_tool_runtime_context(
        call_id=f"call_tool_{uuid.uuid4().hex[:12]}",
        parent_call_id=(calls.child if delegated else calls.root).agent_call_id,
        root_call_id=calls.root.agent_call_id,
        conversation_id=calls.conversation_id,
        message_id=f"msg_{uuid.uuid4().hex[:12]}",
        agent_id=main_agent.id,
        tenant_id=bootstrapped_tenant,
        user_id=_OWNER,
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DELEGATED if delegated else AgentInvocationMode.DIRECT,
            interactive_client=True,
        ),
    )
    original = await _create_report(calls.root, "Public version")
    tool = tool_registry.get_tool("update_artifact")

    events = [
        event
        async for event in tool.run(
            {
                "artifact_id": original.id,
                "expected_content_hash": canonical_json_hash(original.content),
                "content": {"title": "Plan", "content": _SECRET},
            },
            runtime=runtime,
        )
    ]

    assert [event.content for event in events if event.type == EventType.ERROR] == []
    live = [
        event.content
        for event in events
        if event.type == EventType.DELTA and event.metadata.additional_data.get("live_output")
    ]
    (end,) = [event for event in events if event.type == EventType.END]
    (artifact_id,) = end.content["result"]["artifact_ids"]
    stored = await ArtifactReadStore(db).get_artifact(artifact_id)
    projected_end = await LiveDraftWithholder().project(event_to_public_dict(end))
    if not delegated:
        assert stored.draft is None
        assert projected_end["content"]["result"] == end.content["result"]
        assert any(frame["type"] == "artifact_result_delta" for frame in live)
        assert _SECRET in json.dumps(live)
        return
    assert live == [{"type": "artifact_draft", "artifact_type": "report", "label": "Report"}]
    assert stored.draft.owner_call_id == calls.child.agent_call_id
    assert projected_end["content"]["result"] == {
        "type": "artifact_draft",
        "artifact_type": "report",
        "label": "Report",
    }
    assert _SECRET not in json.dumps(projected_end)


@pytest.mark.protected_behavior("security-0033")
async def test_private_child_snapshot_pages_keep_their_source_but_published_artifacts_remain_public(
    calls: Calls, bootstrapped_tenant: str
) -> None:
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.agents.tool_executor import ToolExecutor
    from agentflow_core.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY
    from agentflow_core.context.tool_context import get_tools, set_tools
    from agentflow_core.first_party.builtins.cached_result import _wait_for_execution_response
    from agentflow_core.models.executable import ExecutionContext, reserve_owned_seq_block
    from agentflow_core.tools.result_cache import get_result_cache
    from tests.fixtures.principals import set_full_context_fixture

    db = await get_database()
    main = next(agent for agent in await AgentCatalogStore(db).list_agents(limit=None) if agent.name == "MainAgent")
    await ConversationService.update_conversation(calls.conversation_id, agent_id=main.id)
    set_full_context_fixture(bearer_token=None, tenant_id=bootstrapped_tenant, user_id=_OWNER, agent_id=main.id)
    artifact = await _create_report(calls.child)
    historical = {"id": artifact.id, "artifact_type": "report", "content": {"title": "Plan", "content": _SECRET}}
    await ExecutionService.complete_execution_part(
        build_execution_part_id(calls.conversation_id, calls.child.agent_call_id), output_data=historical
    )
    await _present(calls.root, artifact.id)
    current_text = "CURRENT-PUBLISHED-REPORT"
    await ArtifactService.update_artifact_content_for_user(
        artifact.id, {"title": "Plan", "content": current_text}, "part_user_current", _OWNER
    )
    encoded = json.dumps(historical, ensure_ascii=False, separators=(",", ":"))
    cache_id_ref = await get_result_cache().store_ref(
        calls.conversation_id,
        encoded,
        tool_name="ResearchAgent",
        tool_call_id=calls.child.agent_call_id,
        ttl_seconds=300,
    )
    cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
    assert cache_id is not None
    agent = await (await AgentFactory.create_from_db(main.id)).with_runtime_tool_catalog()
    request_context = RuntimeContext(
        memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, interactive_client=True
    )
    selected = agent.resolve_selected_tool_names(None, request_context=request_context)
    assert "get_cached_result" in selected
    previous_tools = get_tools()
    set_tools(selected)
    try:
        executor = ToolExecutor(
            tool_manager=agent.tool_manager,
            memory_manager=agent.memory_manager,
            agent_name=agent.name,
            agent_id=main.id,
            expected_tool_fingerprints=agent._active_tool_policy_fingerprints,
            allowed_tool_names=selected,
            runtime_tool_fingerprints={
                name: fingerprint for name, fingerprint in agent._run_tool_fingerprints.items() if name in selected
            },
        )

        async def read(source_id: str, path: str, call_id: str):
            initial_seq, seq_block_end = await reserve_owned_seq_block(calls.conversation_id)
            context = ExecutionContext(
                call_id=calls.root.agent_call_id,
                root_call_id=calls.root.agent_call_id,
                conversation_id=calls.conversation_id,
                user_id=_OWNER,
                stream=True,
                verbose=True,
                initial_seq=initial_seq,
                seq_block_end=seq_block_end,
                active_model="openai/gpt-5.4",
            )
            events = [
                event
                async for event in executor.execute(
                    tool_calls=[
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": "get_cached_result",
                                "arguments": json.dumps({"cache_id": source_id, "path": path}),
                            },
                        }
                    ],
                    context=context,
                    request_context=request_context,
                )
            ]
            assert not [event for event in events if event.type == EventType.ERROR]
            stored = await _wait_for_execution_response(calls.conversation_id, call_id)
            assert stored is not None and stored.status == "completed"
            (message,) = [message for message in context.conversation_history if message.get("role") == "tool"]
            natural = json.loads(message["content"])
            return events, stored, natural

        private_reads = []
        for index, source_id in enumerate((calls.child.agent_call_id, cache_id)):
            call_id = f"call_private_page_{uuid.uuid4().hex[:10]}"
            events, part, natural = await read(source_id, "content.content", call_id)
            assert natural["text"] == _SECRET
            assert part.output_data == natural
            assert part.extra_metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] is True
            public_events = [event_to_public_dict(event) for event in events]
            assert _SECRET not in json.dumps(public_events)
            assert "artifact_draft" in json.dumps(public_events)
            private_reads.append(part)
            if index == 0:
                await _assert_diagnostic_visibility(
                    calls,
                    bootstrapped_tenant,
                    artifact.id,
                    json.dumps(natural),
                    withheld=True,
                    actual_tool_call_id=part.call_id,
                )

        # The retained root-owned scalar result must preserve the ORIGINAL private read provenance.
        events, repeated, repeated_natural = await read(
            private_reads[0].call_id, "text", f"call_repeat_{uuid.uuid4().hex[:10]}"
        )
        assert repeated_natural["text"] == _SECRET
        assert repeated.extra_metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] is True
        assert _SECRET not in json.dumps([event_to_public_dict(event) for event in events])
        privacy = await load_artifact_privacy_context(calls.conversation_id)
        public_parts = withhold_drafts_from_parts([*private_reads, repeated], privacy)
        assert _SECRET not in json.dumps([part.model_dump(mode="json") for part in public_parts])
        assert all(ARTIFACT_PRIVATE_RESULT_METADATA_KEY not in part.extra_metadata for part in public_parts)

        # The canonical published artifact is a distinct positive read, not a historical child snapshot.
        events, public_part, public_natural = await read(artifact.id, "content", f"call_public_{uuid.uuid4().hex[:10]}")
        assert public_natural["text"] == current_text
        assert ARTIFACT_PRIVATE_RESULT_METADATA_KEY not in public_part.extra_metadata
        assert current_text in json.dumps([event_to_public_dict(event) for event in events])
        await _assert_diagnostic_visibility(
            calls,
            bootstrapped_tenant,
            artifact.id,
            json.dumps(public_natural),
            withheld=False,
            actual_tool_call_id=public_part.call_id,
        )
        retained = await ConversationService.get_execution_response_by_call_id(
            calls.conversation_id, calls.child.agent_call_id
        )
        assert retained.output_data == historical
    finally:
        set_tools(previous_tools)
