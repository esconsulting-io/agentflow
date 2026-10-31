"""Real PostgreSQL proof that /chat admits input before it waits for root-turn ownership.

Every chat turn commits its user message and run row, then waits for the
conversation's root-turn lease, then prepares. Failures before hand-off settle
the run and persist the error while the turn still owns the conversation, and
only then release it.
"""

from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.endpoints import execution as execution_endpoint, shared as shared_endpoint
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from framework.agents.conversation_memory import HistoryBudgetExceeded
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.cancellation import OperationCancelled
from framework.database.connection import get_async_session, get_database
from framework.models.agent_models import AgentConfig
from framework.services.conversation_root_turn_service import acquire_root_turn, release_root_turn
from framework.services.conversation_service import ConversationService
from framework.utils import conversation_serializer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.conftest import provision_disposable_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database]

OWNER = canonical_test_user_id("chat-admission-owner")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def disposable_processing_tenant():
    """The chat registry bootstraps system agents into its tenant; keep them out of the shared session database."""
    async with provision_disposable_tenant() as tenant:
        yield tenant


@pytest.fixture
async def chat(processing_tenant):
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=processing_tenant)
    app = FastAPI()
    app.include_router(execution_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[execution_endpoint.get_current_principal] = lambda: principal
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    db = await get_database()
    agent = await db.create_agent(
        AgentConfig(
            id=f"admission_agent_{uuid.uuid4().hex}",
            name=f"Admission{uuid.uuid4().hex}",
            is_system_agent=False,
            enable_reflection=False,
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
        await db.delete_conversation(conversation.id)
        await db.delete_agent(agent.id)


@pytest.fixture
def lease_released(monkeypatch):
    """Resolves once the chat turn's own root-turn lease is released."""
    released = asyncio.Event()
    real_release = conversation_serializer.release_root_turn

    async def observe(authority):
        await real_release(authority)
        released.set()

    monkeypatch.setattr(conversation_serializer, "release_root_turn", observe)
    return released


def _fail_last_pre_handoff_step(monkeypatch, failure: BaseException) -> None:
    # The final pre-hand-off step runs after admission, acquisition and preparation.
    async def fail(**_kwargs):
        raise failure

    monkeypatch.setattr(execution_endpoint, "prepare_prompt_guardrails", fail)


async def _post(client, agent_id: str, conversation_id: str, message_id: str, *, stream: bool) -> httpx.Response:
    return await client.post(
        f"/api/v1/agent/{agent_id}/chat",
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
    monkeypatch.setattr(conversation_serializer, "ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS", 0.5)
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
    assert await _error_types(conversation_id) == ["HTTPException"]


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


async def test_stream_announces_a_wait_only_when_acquisition_waits(chat, lease_released, monkeypatch):
    client, agent_id, conversation_id = chat
    _fail_last_pre_handoff_step(monkeypatch, RuntimeError("stop after preparation"))
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None

    async def release_later() -> None:
        # Comfortably past the 1 s announcement threshold.
        await asyncio.sleep(2.5)
        await release_root_turn(holder.authority)

    releaser = asyncio.create_task(release_later())
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    response = await _post(client, agent_id, conversation_id, message_id, stream=True)
    await releaser

    assert response.status_code == 200, response.text
    assert len(_wait_events(response)) == 1
    await asyncio.wait_for(lease_released.wait(), timeout=5)
    run = await _run_row(conversation_id, message_id)
    assert run.status == "failed" and run.error_info["error_type"] == "RuntimeError"
    assert run.root_turn_generation == holder.authority.generation + 1
