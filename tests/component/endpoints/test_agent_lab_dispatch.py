"""A normal Lab lane cannot dispatch a client-altered configuration or another lane's provenance."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints import agent_lab_dispatch as dispatch
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE, ConversationData, ConversationPartData
from agentflow_core.utils.datetime_utils import utc_now_aware


@pytest.fixture
def stored_lane(monkeypatch):
    from agentflow_core.app.agent_lab_sessions import AGENT_LAB_EVENT_KEY, AGENT_LAB_MESSAGE_EVENT

    candidate = {
        "id": "slot",
        "kind": "agent",
        "agent_id": "agent",
        "name": "Agent",
        "display_name": "Agent",
        "conversation_id": "child",
        "runtime_overrides": {"temperature": 0.2},
    }
    parent = ConversationData(
        id="session",
        created_at=utc_now_aware(),
        updated_at=utc_now_aware(),
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={"agent_lab": {"candidates": [candidate]}},
    )
    child = ConversationData(
        id="child",
        created_at=utc_now_aware(),
        updated_at=utc_now_aware(),
        agent_id="agent",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={"agent_lab": {"experiment_id": "session", "candidate_id": "slot"}},
    )
    response = {
        "candidate_id": "slot",
        "message_id": "lane-message",
        "runtime_overrides": {"temperature": 0.2},
        "effective_config": {"selected_tools": ["search_web"]},
    }
    part = ConversationPartData(
        id="comparison",
        conversation_id="session",
        part_type="system_event",
        seq=1,
        content="Use evidence.",
        extra_metadata={AGENT_LAB_EVENT_KEY: AGENT_LAB_MESSAGE_EVENT, "responses": [response]},
    )
    services = SimpleNamespace(
        get_conversation=AsyncMock(return_value=parent), get_conversation_parts=AsyncMock(return_value=[part])
    )
    monkeypatch.setattr(dispatch, "ConversationService", services)
    monkeypatch.setattr(
        dispatch,
        "current_job_claim",
        lambda: SimpleNamespace(job_id=dispatch.agent_lab_lane_job_id("child", "lane-message")),
    )
    session = AsyncMock()
    monkeypatch.setattr(
        dispatch,
        "get_database",
        AsyncMock(
            return_value=SimpleNamespace(
                async_session_factory=lambda: session,
            )
        ),
    )
    monkeypatch.setattr(dispatch, "lock_processing_claim_in_session", AsyncMock())
    request = {
        "conversation_id": "child",
        "message_id": "lane-message",
        "message": "Use evidence.",
        "temperature": 0.2,
        "selected_tools": ["search_web"],
        "stream": True,
        "debug": True,
        "attachment_ids": [],
        "automated": False,
        "origin_type": AGENT_LAB_ORIGIN_TYPE,
    }
    return child, parent, response, part, services, request


@pytest.mark.parametrize("kind,parent_id", [("agent", None), ("sub_agent", "parent")])
async def test_stored_dispatch_accepts_root_and_subagent_configuration_without_provider_calls(
    stored_lane, kind, parent_id
):
    child, parent, _, _, services, request = stored_lane
    parent.metadata["agent_lab"]["candidates"][0].update(kind=kind, parent_agent_id=parent_id)
    await dispatch.require_agent_lab_dispatch(
        child, BaseAgentRequest(**request), agent_id="agent", kind=kind, parent_agent_id=parent_id
    )
    services.get_conversation.assert_awaited_once_with("session")
    query = services.get_conversation_parts.await_args
    assert query.args == ("session",)
    assert query.kwargs["limit"] == 2
    assert query.kwargs["extra_metadata_contains"]["responses"] == [
        {"candidate_id": "slot", "message_id": "lane-message"}
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"retry_failed_turn": True},
        {"temperature": 0.9},
        {"selected_tools": []},
        {"skills": ["unrecorded"]},
        {"max_turns": 5},
        {"message": "Unrecorded confidential prompt"},
        {"attachment_ids": ["11111111-1111-4111-8111-111111111111"]},
        {"automated": True},
        {"response_variants": [{"temperature": 0.8}, {"temperature": 0.9}]},
    ],
)
async def test_unrecorded_behavior_prompt_or_attachment_is_refused(stored_lane, changes):
    child, _, _, _, _, request = stored_lane
    with pytest.raises(HTTPException) as error:
        await dispatch.require_agent_lab_dispatch(
            child, BaseAgentRequest(**{**request, **changes}), agent_id="agent", kind="agent"
        )
    assert error.value.status_code == 409
    assert "Unrecorded confidential prompt" not in error.value.detail


@pytest.mark.parametrize("broken", ["child", "candidate", "parent", "kind", "message", "duplicate", "observed"])
async def test_lane_requires_exact_persisted_parent_candidate_and_response_provenance(stored_lane, broken):
    child, parent, response, part, services, request = stored_lane
    candidate = parent.metadata["agent_lab"]["candidates"][0]
    kind, parent_id = "agent", None
    if broken == "child":
        candidate["conversation_id"] = "another-child"
    if broken == "candidate":
        candidate["id"] = "another-slot"
    if broken == "parent":
        candidate.update(kind="sub_agent", parent_agent_id="stored-parent")
        kind, parent_id = "sub_agent", "different-parent"
    if broken == "kind":
        kind = "sub_agent"
    if broken == "message":
        services.get_conversation_parts.return_value = []
    if broken == "duplicate":
        services.get_conversation_parts.return_value = [part, part]
    if broken == "observed":
        response["observed"] = True
    with pytest.raises(HTTPException) as error:
        await dispatch.require_agent_lab_dispatch(
            child, BaseAgentRequest(**request), agent_id="agent", kind=kind, parent_agent_id=parent_id
        )
    assert error.value.status_code == 409


async def test_standalone_tool_cannot_write_into_a_lab_lane(stored_lane):
    child, _, _, _, services, _ = stored_lane
    with pytest.raises(HTTPException) as error:
        await dispatch.require_agent_lab_dispatch(child, None, agent_id="agent", kind="tool")
    assert error.value.status_code == 409
    services.get_conversation.assert_not_awaited()


async def test_public_generic_start_cannot_bypass_the_durable_lane_job(stored_lane, monkeypatch):
    child, _, _, _, _, request = stored_lane
    monkeypatch.setattr(dispatch, "current_job_claim", lambda: None)
    with pytest.raises(HTTPException) as error:
        await dispatch.require_agent_lab_dispatch(child, BaseAgentRequest(**request), agent_id="agent", kind="agent")
    assert error.value.status_code == 409
    assert "durable Start or Retry" in error.value.detail
