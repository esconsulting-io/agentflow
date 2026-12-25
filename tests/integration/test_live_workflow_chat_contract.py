"""Real-PG contract tests for live workflow-chat (journey-node) conversations.

A journey kickoff is a non-stream m2m ``POST /agents/{id}/chat`` whose machine
principal carries the delegated owner in the ``x-agentflow-user-id`` header. The
conversation row, owner grant, and visibility grants are committed by
``resolve_or_create_conversation`` before the agent run starts, so the SPA
must be able to:

1. **List immediately** — the in-flight ``workflow_chat`` conversation (still
   untitled, only a user part) is visible to the delegated owner and, when
   ``conversation_access.visibility == "tenant"``, to every tenant member,
   with ``has_active_generation`` reporting the live run.
2. **Attach mid-run** — ``GET /api/v1/conversations/{id}/stream`` is a
   durable snapshot SSE keyed on conversation access (not on who started the
   run): a tenant viewer that never touched the kickoff request attaches
   over real HTTP/SSE and receives the initial snapshot, progressive
   assistant-text checkpoints, and the ``conversation_stream_complete``
   sentinel when the run finishes.
3. **Follow up** — the owner grant satisfies the ``editor`` requirement for
   continuation turns; tenant-wide visibility grants are viewer-only (watch,
   not write) and the denial is the opaque 404 used everywhere else.
4. **Review artifacts** — an active workflow artifact review delegates only
   that artifact's mutation to a tenant viewer. The conversation stays
   read-only, and the delegated access ends when the review marker resolves.

These tests run against a real PostgreSQL instance; the attach test drives
the real SSE endpoint through an ASGI client with only authentication
overridden.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
import os
from typing import Any, AsyncIterator
import uuid

from fastapi import FastAPI
import httpx
import pytest
import uvicorn

from agentflow_core import conversation_part_store
from agentflow_core.agents.response_write_fences import bind_response_root
from agentflow_core.app.endpoints import conversations as conversations_endpoint, execution as execution_routes
from agentflow_core.app.endpoints.shared import (
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    ConversationAccessPolicy,
    conversation_access_policy_to_grants,
)
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.context.tool_context import get_auth_principal, set_auth_principal
from agentflow_core.conversation_access import verify_conversation_access
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.usefixtures("requires_database", "fresh_database_instance"),
    pytest.mark.integration,
    pytest.mark.asyncio,
]

_TEST_RUN_ID = uuid.uuid4().hex[:8]
_OWNER_USER_ID = canonical_test_user_id(f"wfchat_owner_{_TEST_RUN_ID}")
_TENANT_MEMBER_USER_ID = canonical_test_user_id(f"wfchat_member_{_TEST_RUN_ID}")
_AGENT_ID = f"agent_wfchat_{_TEST_RUN_ID}"

_EVENT_TIMEOUT_SEC = 15.0
_STREAM_POLL_INTERVAL_SEC = 0.2


@pytest.fixture(autouse=True)
async def _seeded_agent(fresh_database_instance):
    """``conversations.agent_id`` has an FK to ``agents.id`` — seed a real row."""
    db = await get_database()
    if await AgentDefinitionStore(db).get_agent(_AGENT_ID) is None:
        now = utc_now_naive()
        await AgentCatalogStore(db).create_agent(
            AgentConfig(
                id=_AGENT_ID,
                name=_AGENT_ID,
                description="Live workflow-chat contract test agent",
                icon="test",
                sub_agent_count=0,
                llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0},
                created_at=now,
                updated_at=now,
                is_active=True,
            )
        )
    yield
    await AgentCatalogStore(db).delete_agent(_AGENT_ID)


async def _create_in_flight_workflow_conversation(
    *,
    visibility: str = "tenant",
    agent_id: str = _AGENT_ID,
) -> dict[str, str]:
    """Persist exactly what a journey kickoff commits before its run starts:

    conversation row (workflow_chat, per-run origin id, default title) with
    owner + visibility grants, a running ``conversation_runs`` row, and the
    kickoff user message — no assistant output and no generated title yet.
    """
    access_grants = conversation_access_policy_to_grants(
        ConversationAccessPolicy(visibility=visibility),
        tenant_grant_source=CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
        share_grant_source=CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    )
    origin_id = f"journey_run_{uuid.uuid4().hex[:10]}"
    conversation, was_created = await ConversationService.get_or_create_conversation_by_origin(
        owner_user_id=_OWNER_USER_ID,
        origin_type="workflow_chat",
        origin_id=origin_id,
        title="New Conversation",
        agent_id=agent_id,
        metadata={"auto_created": True},
        origin_metadata={"surface": "journey"},
        access_grants=access_grants,
    )
    assert was_created is True

    message_id = f"up_{uuid.uuid4().hex[:12]}"
    root_call_id = f"agent_{uuid.uuid4().hex[:12]}"
    run_id = await agent_chat_runtime.start_conversation_run(
        conversation_id=conversation.id,
        message_id=message_id,
        root_call_id=root_call_id,
        user_id=_OWNER_USER_ID,
        agent_id=agent_id,
        stream=False,
        origin_type="workflow_chat",
        execution_kind="foreground",
    )

    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id)
    await ConversationService.add_user_message_part(
        conversation_id=conversation.id,
        content="Summarize the latest journey signals for this account.",
        seq=seq,
        part_id=message_id,
        root_call_id=root_call_id,
    )

    return {
        "conversation_id": conversation.id,
        "run_id": run_id,
        "root_call_id": root_call_id,
    }


@asynccontextmanager
async def _workflow_writer(seeded: dict[str, str]):
    """Own the already admitted workflow run while its actual checkpoints are written."""
    previous_principal = get_auth_principal()
    tenant = os.environ["TENANT"]
    set_auth_principal(authenticated_principal_fixture(user_id=_OWNER_USER_ID, tenant_name=tenant))
    try:
        async with hold_root_turn(
            tenant_id=tenant, conversation_id=seeded["conversation_id"], run_id=seeded["run_id"]
        ) as lease:
            with bind_root_turn(lease), bind_response_root(seeded["root_call_id"]):
                yield
    finally:
        set_auth_principal(previous_principal)


async def test_in_flight_workflow_chat_is_listable_immediately_for_owner_and_tenant():
    """The kickoff commit alone (no assistant text, no title) makes the
    conversation appear in the owner's AND a tenant member's conversation
    list with ``has_active_generation`` true and viewer-level tenant access.
    """
    db = await get_database()
    seeded = await _create_in_flight_workflow_conversation(visibility="tenant")
    conversation_id = seeded["conversation_id"]
    private_seeded = await _create_in_flight_workflow_conversation(visibility="private")
    private_conversation_id = private_seeded["conversation_id"]

    try:
        for user_id in (_OWNER_USER_ID, _TENANT_MEMBER_USER_ID):
            listed = await ConversationService.list_conversations(
                user_id=user_id,
                agent_id=_AGENT_ID,
                origin_type="workflow_chat",
            )
            listed_by_id = {conv.id: conv for conv in listed}
            assert conversation_id in listed_by_id, f"in-flight workflow_chat not listed for {user_id}"
            row = listed_by_id[conversation_id]
            assert row.has_active_generation is True
            assert row.origin_type == "workflow_chat"
            assert row.title == "New Conversation"

        # visibility=private stays owner-only.
        member_listed_ids = {
            conv.id
            for conv in await ConversationService.list_conversations(
                user_id=_TENANT_MEMBER_USER_ID,
                agent_id=_AGENT_ID,
                origin_type="workflow_chat",
            )
        }
        assert private_conversation_id not in member_listed_ids

        # Access levels drive the SPA composer: owner can write, tenant
        # members watch.
        owner_view = await ConversationStore(db).get_conversation(conversation_id, user_id=_OWNER_USER_ID)
        member_view = await ConversationStore(db).get_conversation(conversation_id, user_id=_TENANT_MEMBER_USER_ID)
        assert owner_view is not None and owner_view.access_level == "owner"
        assert member_view is not None and member_view.access_level == "viewer"
    finally:
        await ConversationStore(db).delete_conversation(conversation_id)
        await ConversationStore(db).delete_conversation(private_conversation_id)


async def test_tenant_viewer_can_complete_active_workflow_artifact_review():
    """A workflow chat stays read-only while its tenant-visible review work is actionable."""
    db = await get_database()
    seeded = await _create_in_flight_workflow_conversation(visibility="tenant")
    conversation_id = seeded["conversation_id"]

    try:
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="draft_email",
            content={
                "to": ["reviewer@example.com"],
                "subject": "Workflow review ready",
                "body": "Workflow review ready for the tenant inbox.",
            },
            created_by_part_id=seeded["root_call_id"],
            state={"stream_status": "complete"},
        )

        assert (
            await ConversationGrantStore(db).verify_conversation_access(
                conversation_id,
                _TENANT_MEMBER_USER_ID,
                required_access_level="editor",
            )
            is False
        )
        assert (
            await ConversationGrantStore(db).verify_artifact_mutation_access(
                conversation_id,
                artifact.id,
                _TENANT_MEMBER_USER_ID,
            )
            is True
        )

        updated = await ArtifactService.update_artifact_state_for_user(
            artifact.id,
            {"sent": True, "sent_at": "2026-07-22T17:00:00Z"},
            _TENANT_MEMBER_USER_ID,
        )

        assert updated is not None
        assert updated.state["sent"] is True
        assert (
            await ConversationGrantStore(db).verify_artifact_mutation_access(
                conversation_id,
                artifact.id,
                _TENANT_MEMBER_USER_ID,
            )
            is False
        )
    finally:
        await ConversationStore(db).delete_conversation(conversation_id)


def _viewer_asgi_app() -> FastAPI:
    """Mirror production mounting (``/api/v1`` prefix) with only auth overridden."""
    app = FastAPI()
    app.include_router(conversations_endpoint.router, prefix="/api/v1")

    async def _viewer_principal() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=_TENANT_MEMBER_USER_ID,
            email="viewer@example.com",
            tenant_name=os.environ["TENANT"],
            name="Tenant Viewer",
        )

    app.dependency_overrides[conversations_endpoint.get_current_principal] = _viewer_principal
    return app


@asynccontextmanager
async def _serve_viewer_app() -> AsyncIterator[str]:
    """Serve the viewer app over real HTTP on this event loop.

    httpx's ``ASGITransport`` buffers the full response body, which deadlocks
    an SSE stream that only ends after the watched run completes — so the SSE
    tests need a real server.
    """
    server = uvicorn.Server(
        uvicorn.Config(_viewer_asgi_app(), host="127.0.0.1", port=0, log_level="warning", lifespan="off", ws="none")
    )
    server_task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(_EVENT_TIMEOUT_SEC):
            while not server.started:
                await asyncio.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=_EVENT_TIMEOUT_SEC)


async def _next_event(queue: asyncio.Queue[dict[str, Any] | BaseException | None]) -> dict[str, Any]:
    event = await asyncio.wait_for(queue.get(), timeout=_EVENT_TIMEOUT_SEC)
    if isinstance(event, BaseException):
        raise event
    assert event is not None, "conversation stream ended before the expected event"
    return event


def _assistant_messages(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [message for message in snapshot["messages"] if message.get("role") == "assistant"]


async def _wait_for_assistant_content(
    queue: asyncio.Queue[dict[str, Any] | BaseException | None],
    *,
    content: str,
) -> dict[str, Any]:
    """Drain stream events until a snapshot carries the expected assistant text."""
    while True:
        event = await _next_event(queue)
        assert event["type"] in {"conversation_snapshot", "conversation_update"}
        content_payload = event["content"]
        messages = (
            content_payload["messages"]
            if event["type"] == "conversation_snapshot"
            else content_payload["delta"]["messages"]
        )
        for message in messages:
            if content in (message.get("content") or ""):
                return message


async def test_tenant_viewer_attaches_mid_run_and_streams_durable_checkpoints():
    """A tenant member who did not start the run attaches over the real HTTP
    SSE endpoint (``GET /api/v1/conversations/{id}/stream``) and sees: the
    kickoff snapshot (active run, user message), progressively longer
    checkpointed assistant text flagged as streaming/partial, and the
    complete sentinel once the run finishes.
    """
    db = await get_database()
    seeded = await _create_in_flight_workflow_conversation(visibility="tenant")
    conversation_id = seeded["conversation_id"]
    root_call_id = seeded["root_call_id"]
    run_id = seeded["run_id"]

    events: asyncio.Queue[dict[str, Any] | BaseException | None] = asyncio.Queue()

    async def _consume(base_url: str) -> None:
        try:
            async with (
                httpx.AsyncClient(base_url=base_url) as client,
                client.stream(
                    "GET",
                    f"/api/v1/conversations/{conversation_id}/stream",
                    params={"poll_interval": _STREAM_POLL_INTERVAL_SEC},
                ) as response,
            ):
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                sse_id: str | None = None
                async for line in response.aiter_lines():
                    if line.startswith("id: "):
                        sse_id = line.removeprefix("id: ")
                    elif line.startswith("data: "):
                        payload = json.loads(line.removeprefix("data: "))
                        if isinstance(payload, dict) and payload.get("type") in {
                            "conversation_snapshot",
                            "conversation_update",
                            "conversation_stream_complete",
                        }:
                            payload["_sse_id"] = sse_id
                            await events.put(payload)
            await events.put(None)
        except BaseException as exc:
            await events.put(exc)
            raise

    exit_stack = AsyncExitStack()
    base_url = await exit_stack.enter_async_context(_serve_viewer_app())
    consumer = asyncio.create_task(_consume(base_url))
    try:
        first = await _next_event(events)
        assert first["type"] == "conversation_snapshot"
        assert first["_sse_id"].startswith(f"conversation:{conversation_id}:seq:{first['seq']}:replay:")
        snapshot = first["content"]
        assert snapshot["is_active"] is True
        assert run_id in snapshot["active_run_ids"]
        user_messages = [m for m in snapshot["messages"] if m.get("role") == "user"]
        assert any("journey signals" in (m.get("content") or "") for m in user_messages)
        assert not _assistant_messages(snapshot)

        # The subscriber owns no producer grant. The separate producer acquires
        # the real existing run before issuing progressive checkpoints.
        await exit_stack.enter_async_context(_workflow_writer(seeded))
        # First durable checkpoint: the run begins streaming assistant text.
        part_seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
        part_id = f"seg_{uuid.uuid4().hex[:12]}"
        await ExecutionService.begin_assistant_message_state(
            conversation_id=conversation_id,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            seq=part_seq,
            part_id=part_id,
            content="Reviewing the journey",
        )
        partial = await _wait_for_assistant_content(events, content="Reviewing the journey")
        assert partial["metadata"]["stream_state"] == "streaming"
        assert partial["metadata"]["partial"] is True

        # Mid-run checkpoint: the same durable row grows.
        await ExecutionService.checkpoint_assistant_message_state(
            part_id=part_id,
            content="Reviewing the journey signals: usage is up 14% week-over-week",
        )
        grown = await _wait_for_assistant_content(events, content="usage is up 14% week-over-week")
        assert grown["metadata"]["partial"] is True

        # Terminal checkpoint + run completion → final text, complete sentinel.
        await ExecutionService.checkpoint_assistant_message_state(
            part_id=part_id,
            content="Reviewing the journey signals: usage is up 14% week-over-week. Recommend an expansion call.",
            stream_state="completed",
        )
        assert await agent_chat_runtime.settle_conversation_run(run_id=run_id, status="completed") is None

        final = await _wait_for_assistant_content(events, content="Recommend an expansion call.")
        assert final["metadata"].get("partial") is not True

        while True:
            event = await _next_event(events)
            if event["type"] == "conversation_stream_complete":
                assert event["_sse_id"].endswith(":complete")
                break
            assert event["type"] == "conversation_update"
        assert await asyncio.wait_for(events.get(), timeout=_EVENT_TIMEOUT_SEC) is None
        await asyncio.wait_for(consumer, timeout=_EVENT_TIMEOUT_SEC)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await exit_stack.aclose()
        await ConversationStore(db).delete_conversation(conversation_id)


async def test_attach_disconnect_does_not_cancel_run_and_reattach_recovers():
    """Failure-mode contract for mid-run attach: dropping the SSE connection
    is only a subscriber leaving — the run row stays ``running`` and the
    partial assistant text stays durable — and a reconnect with the dropped
    stream's ``Last-Event-ID`` cursor receives a full recovery snapshot.
    """
    db = await get_database()
    seeded = await _create_in_flight_workflow_conversation(visibility="tenant")
    conversation_id = seeded["conversation_id"]
    root_call_id = seeded["root_call_id"]
    run_id = seeded["run_id"]

    resources = AsyncExitStack()
    try:
        await resources.enter_async_context(_workflow_writer(seeded))
        part_seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
        await ExecutionService.begin_assistant_message_state(
            conversation_id=conversation_id,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            seq=part_seq,
            part_id=f"seg_{uuid.uuid4().hex[:12]}",
            content="Partial answer before the viewer disconnects",
        )

        async with _serve_viewer_app() as base_url, httpx.AsyncClient(base_url=base_url) as client:
            stream_path = f"/api/v1/conversations/{conversation_id}/stream"
            dropped_sse_id: str | None = None
            async with client.stream(
                "GET",
                stream_path,
                params={"poll_interval": _STREAM_POLL_INTERVAL_SEC},
            ) as response:
                assert response.status_code == 200
                async for line in response.aiter_lines():
                    if line.startswith("id: "):
                        dropped_sse_id = line.removeprefix("id: ")
                    elif line.startswith("data: "):
                        break
                # Exiting the context drops the connection mid-stream while
                # the run is still active.
            assert dropped_sse_id is not None

            run = await ConversationService.get_run(run_id)
            assert run is not None and run.status == "running"

            async with client.stream(
                "GET",
                stream_path,
                params={"poll_interval": _STREAM_POLL_INTERVAL_SEC},
                headers={"Last-Event-ID": dropped_sse_id},
            ) as response:
                assert response.status_code == 200
                recovered: dict[str, Any] | None = None
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        payload = json.loads(line.removeprefix("data: "))
                        if isinstance(payload, dict) and payload.get("type") == "conversation_snapshot":
                            recovered = payload
                            break
                assert recovered is not None
                assert recovered["recovery"]["requested_cursor"] == dropped_sse_id
                snapshot = recovered["content"]
                assert snapshot["is_active"] is True
                assert run_id in snapshot["active_run_ids"]
                assert any(
                    "Partial answer before the viewer disconnects" in (message.get("content") or "")
                    for message in _assistant_messages(snapshot)
                )
        assert await agent_chat_runtime.settle_conversation_run(run_id=run_id, status="completed") is None
    finally:
        await resources.aclose()
        await ConversationStore(db).delete_conversation(conversation_id)


async def test_follow_up_turn_access_owner_editor_tenant_viewer():
    """Continuation turns require editor access: the delegated owner passes,
    tenant-visibility members are watch-only — a viewer's follow-up POST to
    the real chat endpoint is denied with the opaque 404 before any agent
    work starts. The owner-allowed path is asserted at the access-check seam
    (an allowed POST would execute a full LLM run).
    """
    from agentflow_core.app.endpoints import shared as shared_endpoint
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry

    db = await get_database()
    main_agent_row = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert main_agent_row is not None
    seeded = await _create_in_flight_workflow_conversation(
        visibility="tenant",
        agent_id=main_agent_row.id,
    )
    conversation_id = seeded["conversation_id"]

    app = FastAPI()
    app.include_router(execution_routes.router, prefix="/api/v1")

    # get_agent_by_id resolves through the registry the app lifespan installs;
    # this test app has no lifespan, so install one for its duration.
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())

    async def _viewer_machine_principal() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=_TENANT_MEMBER_USER_ID,
            email="machine@example.com",
            tenant_name=os.environ["TENANT"],
            name="Journey M2M Client",
            principal_type="machine",
            auth0_client_id="journey-m2m-test",
            token_scopes=["agentflow:agent:chat"],
        )

    app.dependency_overrides[conversations_endpoint.get_current_principal] = _viewer_machine_principal

    try:
        assert (
            await verify_conversation_access(
                conversation_id,
                _OWNER_USER_ID,
                required_access_level="editor",
            )
            is True
        )
        assert (
            await verify_conversation_access(
                conversation_id,
                _TENANT_MEMBER_USER_ID,
                required_access_level="viewer",
            )
            is True
        )

        # The conversation belongs to MainAgent, so a 404 here is the viewer's
        # editor-access denial rather than an unrelated agent mismatch.
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                f"/api/v1/agents/{main_agent_row.id}/chat",
                json={
                    "message": "What changed since the kickoff summary?",
                    "conversation_id": conversation_id,
                    "message_id": f"up_{uuid.uuid4().hex[:12]}",
                    "stream": False,
                    "automated": False,
                },
            )
        assert response.status_code == 404
        assert response.json()["detail"] == f"Conversation {conversation_id} not found."
    finally:
        shared_endpoint.set_agent_registry(previous_registry)
        await ConversationStore(db).delete_conversation(conversation_id)
