"""Real PostgreSQL proof that /chat admits input before it waits for root-turn ownership.

Every chat turn commits its user message and run row, then waits for the
conversation's root-turn lease, then prepares. Failures before hand-off settle
the run and persist the error while the turn still owns the conversation, and
only then release it.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from app import agent_start_service as execution_endpoint
from app.api_errors import ApiError, api_error_handler
from app.endpoints import execution as execution_routes, shared as shared_endpoint
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from framework.agents.conversation_memory import HistoryBudgetExceeded
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.cancellation import OperationCancelled
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import get_async_session, get_database
from framework.database.conversation_store import ConversationStore
from framework.execution import root_turn
from framework.execution.root_turn_leases import acquire_root_turn, release_root_turn
from framework.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

OWNER = canonical_test_user_id("chat-admission-owner")


@pytest.fixture
async def chat(processing_tenant, monkeypatch):
    """Own the funded chat's catalog and accounting; the registry performs normal bootstrap."""
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=processing_tenant)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(execution_routes.router, prefix="/api/v1")
    app.dependency_overrides[execution_routes.get_current_principal] = lambda: principal
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    db = await get_database()
    from framework.tenant_models.tenant_llm_service import get_tenant_llm_service
    from tests.fixtures.tenant_model_policy import use_platform_provider_keys

    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "OPENROUTER_API_KEY")
    model_service = get_tenant_llm_service()
    policy = await model_service.get_model_policy(processing_tenant)
    await model_service.set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models | {"openai/gpt-5.4", "openrouter/anthropic/claude-sonnet-4.6"}),
        updated_by="chat-admission-test",
    )
    agent = await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=f"admission_agent_{uuid.uuid4().hex}",
            name=f"Admission{uuid.uuid4().hex}",
            is_system_agent=False,
            retrieval_mode="both",  # This fixture verifies the configured policy persisted during admission.
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=OWNER, title="Existing conversation", agent_id=agent.id
    )
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            yield client, agent.id, conversation.id
    finally:
        shared_endpoint.set_agent_registry(previous_registry)
        await ConversationStore(db).delete_conversation(conversation.id)
        await AgentCatalogStore(db).delete_agent(agent.id)


@pytest.fixture
def lease_released(monkeypatch):
    """Resolves once the chat turn's own root-turn lease is released."""
    released = asyncio.Event()
    real_release = root_turn.release_root_turn

    async def observe(authority):
        await real_release(authority)
        released.set()

    monkeypatch.setattr(root_turn, "release_root_turn", observe)
    return released


def _fail_last_pre_handoff_step(monkeypatch, failure: BaseException) -> None:
    # The final pre-hand-off step runs after admission, acquisition and preparation.
    async def fail(**_kwargs):
        raise failure

    monkeypatch.setattr("app.agent_chat_execution.prepare_prompt_guardrails", fail)


async def _post(client, agent_id: str, conversation_id: str, message_id: str, *, stream: bool) -> httpx.Response:
    return await client.post(
        f"/api/v1/agents/{agent_id}/chat",
        json={
            "message": "Summarize the account.",
            "conversation_id": conversation_id,
            "message_id": message_id,
            "stream": stream,
        },
    )


def _events(response: httpx.Response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def _wait_events(response: httpx.Response) -> list[dict]:
    return [event for event in _events(response) if "conversation_follow_up_wait" in json.dumps(event)]


async def _run_row(conversation_id: str, message_id: str) -> sa.Row:
    async with get_async_session() as session:
        (row,) = (
            await session.execute(
                sa.text(
                    "SELECT status, error_info, root_turn_generation FROM conversation_runs "
                    "WHERE conversation_id=:conversation_id AND message_id=:message_id"
                ),
                {"conversation_id": conversation_id, "message_id": message_id},
            )
        ).all()
    return row


async def _lease_owner(conversation_id: str) -> object:
    async with get_async_session() as session:
        return await session.scalar(
            sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
            {"id": conversation_id},
        )


async def _error_types(conversation_id: str) -> list[str]:
    parts = await ConversationService.get_conversation_parts(conversation_id)
    return [part.extra_metadata["error_type"] for part in parts if (part.extra_metadata or {}).get("is_error")]


@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_run_status", "expected_error_type"),
    [
        (
            HistoryBudgetExceeded(message_tokens=900_000, budget_tokens=1000, model="openai/gpt-5.4-mini"),
            413,
            "failed",
            "HistoryBudgetExceeded",
        ),
        (RuntimeError("guardrail store unavailable"), 500, "failed", "RuntimeError"),
        (OperationCancelled("agent_cancelled_during_preparation"), 200, "cancelled", None),
    ],
    ids=["history_budget", "internal_error", "cancelled"],
)
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
async def test_pre_handoff_failure_settles_run_while_root_turn_is_held(
    chat, lease_released, monkeypatch, failure, expected_status, expected_run_status, expected_error_type, stream
):
    client, agent_id, conversation_id = chat
    _fail_last_pre_handoff_step(monkeypatch, failure)
    message_id = f"up_{uuid.uuid4().hex[:12]}"

    response = await _post(client, agent_id, conversation_id, message_id, stream=stream)

    assert response.status_code == (200 if stream else expected_status), response.text
    await asyncio.wait_for(lease_released.wait(), timeout=5)
    run = await _run_row(conversation_id, message_id)
    assert run.status == expected_run_status
    assert run.root_turn_generation is not None
    if expected_error_type is None:
        assert run.error_info is None
        assert await _error_types(conversation_id) == []
    else:
        assert run.error_info["error_type"] == expected_error_type
        assert await _error_types(conversation_id) == [expected_error_type]
    if stream:
        # An uncontended turn never announces a wait.
        assert _wait_events(response) == []
    assert await _lease_owner(conversation_id) is None
    user = await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id)
    # Admission persists the agent's resolved mode, never the request's unset value.
    assert user is not None and user.extra_metadata["retrieval_mode"] == "both"


async def test_busy_turn_keeps_admitted_input_and_returns_retryable_503(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    monkeypatch.setattr(root_turn, "ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS", 0.5)
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    try:
        response = await _post(client, agent_id, conversation_id, message_id, stream=False)
    finally:
        await release_root_turn(holder.authority)

    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == "30"
    assert response.headers["X-AgentFlow-Error-Code"] == "root_turn_busy"
    run = await _run_row(conversation_id, message_id)
    assert run.status == "failed" and run.root_turn_generation is None
    user = await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id)
    assert user is not None and user.content == "Summarize the account."
    assert run.error_info["error_type"] == "ApiError"
    # This request never owned the turn; its durable failure cannot issue a response.
    assert await _error_types(conversation_id) == []


@pytest.mark.parametrize("origin_type", [None, "goal_progress"])
async def test_conversation_stop_reaches_older_wait_beyond_first_page(chat, monkeypatch, origin_type):
    from app.endpoints import cancellation

    _, _, conversation_id = chat
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("""
            INSERT INTO conversation_runs (id, conversation_id, root_call_id, status, extra_metadata, updated_at)
            SELECT 'run_stop_' || n, :conversation, 'root_stop_' || n,
                   CASE WHEN n = 0 THEN 'waiting_for_user' WHEN n = 52 THEN 'completed' ELSE 'running' END,
                   jsonb_build_object('origin_type', CASE WHEN n IN (0, 52) THEN 'goal_progress' ELSE 'user_chat' END),
                   now() + interval '1 second' * n
            FROM generate_series(0, 52) AS n
        """),
            {"conversation": conversation_id},
        )
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(cancellation, "cancel_call", cancel)
    monkeypatch.setattr(cancellation, "mark_active_execution_children_cancelled", AsyncMock(return_value=True))
    monkeypatch.setattr(cancellation, "wait_for_call_inactive", AsyncMock(return_value=True))
    expected = {"root_stop_0"} if origin_type else {f"root_stop_{n}" for n in range(52)}
    result = await cancel_active_runs_for_conversation(conversation_id, origin_type=origin_type, require_settled=True)
    assert set(result) == expected
    assert {call.args[0] for call in cancel.await_args_list} == expected


async def test_cancel_while_waiting_settles_run_and_keeps_input(chat):
    client, agent_id, conversation_id = chat
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    try:
        request = asyncio.create_task(_post(client, agent_id, conversation_id, message_id, stream=False))
        async with asyncio.timeout(5):
            while not await ConversationService.list_runs(conversation_id, statuses=("running",)):
                await asyncio.sleep(0.05)
        assert await cancel_active_runs_for_conversation(conversation_id, require_settled=True)
        response = await asyncio.wait_for(request, timeout=5)
    finally:
        await release_root_turn(holder.authority)

    assert response.status_code == 200, response.text
    assert response.json()["run_status"] == "cancelled"
    run = await _run_row(conversation_id, message_id)
    assert run.status == "cancelled" and run.root_turn_generation is None
    assert await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id) is not None


async def test_postgres_admission_rejects_concurrent_input_without_the_redis_preflight(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    barrier = asyncio.Barrier(2)
    real_accept = execution_endpoint.accept_chat_turn

    async def accept_together(**kwargs):
        async with asyncio.timeout(5):
            await barrier.wait()
        return await real_accept(**kwargs)

    async def skip_preflight(**_kwargs):
        pass

    monkeypatch.setattr(execution_endpoint, "accept_chat_turn", accept_together)
    monkeypatch.setattr("app.agent_chat_execution.guard_conversation_turn_serialization", skip_preflight)
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None
    message_ids = [f"up_{uuid.uuid4().hex[:12]}" for _ in range(2)]
    requests = [
        asyncio.create_task(_post(client, agent_id, conversation_id, message_id, stream=False))
        for message_id in message_ids
    ]
    try:
        completed, pending = await asyncio.wait(requests, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        assert len(completed) == len(pending) == 1
        rejected = next(iter(completed)).result()
        assert rejected.status_code == 409, rejected.text
        assert rejected.headers["X-AgentFlow-Error-Code"] == "turn_in_flight"
        runs = await ConversationService.list_runs(conversation_id)
        assert len(runs) == 1 and runs[0].message_id in message_ids
        assert runs[0].status == "running"
        assert await cancel_active_runs_for_conversation(conversation_id, require_settled=True)
        accepted = await asyncio.wait_for(next(iter(pending)), timeout=5)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["run_status"] == "cancelled"
        parts = await ConversationService.get_conversation_parts(conversation_id)
        assert [part.id for part in parts if part.part_type == "user"] == [runs[0].message_id]
        assert (await _run_row(conversation_id, runs[0].message_id)).status == "cancelled"
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
        await release_root_turn(holder.authority)


@pytest.mark.parametrize("release_before_attempt", [True, False], ids=["free-on-arrival", "blocked"])
async def test_stream_announces_a_wait_only_when_acquisition_waits(
    chat, lease_released, monkeypatch, release_before_attempt
):
    client, agent_id, conversation_id = chat
    _fail_last_pre_handoff_step(monkeypatch, RuntimeError("stop after preparation"))
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None
    # Order release against the actual database attempt, independent of pre-admission work.
    released = False
    contended = False
    announced_after: list[float] = []
    real_acquire = root_turn.acquire_root_turn
    real_hold = execution_endpoint.hold_root_turn

    async def release_holder():
        nonlocal released
        await asyncio.wait_for(release_root_turn(holder.authority), 5)
        released = True

    async def acquire(*args, **kwargs):
        nonlocal contended
        if release_before_attempt and not released:
            await release_holder()
        grant = await real_acquire(*args, **kwargs)
        if grant is None:
            contended = True
        return grant

    def observed_hold(*args, on_wait=None, **kwargs):
        assert on_wait is not None
        began = time.monotonic()

        async def announce() -> None:
            assert contended
            announced_after.append(time.monotonic() - began)
            await on_wait()
            await release_holder()

        return real_hold(*args, on_wait=announce, **kwargs)

    monkeypatch.setattr(root_turn, "acquire_root_turn", acquire)
    monkeypatch.setattr(execution_endpoint, "hold_root_turn", observed_hold)
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    try:
        response = await asyncio.wait_for(_post(client, agent_id, conversation_id, message_id, stream=True), 60)
    finally:
        if not released:
            await release_holder()

    assert response.status_code == 200, response.text
    if release_before_attempt:
        assert not contended
        assert announced_after == []
        assert _wait_events(response) == []
    else:
        assert len(_wait_events(response)) == 1
        [waited] = announced_after
        assert waited >= root_turn._WAIT_STATUS_AFTER_SECONDS
    await asyncio.wait_for(lease_released.wait(), timeout=5)
    run = await _run_row(conversation_id, message_id)
    assert run.status == "failed" and run.error_info["error_type"] == "RuntimeError"
    assert run.root_turn_generation == holder.authority.generation + 1
