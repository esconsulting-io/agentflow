"""High-signal tests for the Agent Lab recommendation lifecycle seams."""

import copy
from dataclasses import asdict
from datetime import datetime, timezone
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.agent_lab.agent_lab_resource_reads import AgentLabResourceCatalog
from agentflow_core.app import agent_lab_sessions, candidate_config
from agentflow_core.app.conversations import conversation_trace_service
from agentflow_core.app.endpoints import agent_lab, agent_lab_evidence, agent_lab_session_state
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.base import ConversationData, ConversationPartData
from agentflow_core.llm.model_registry import get_code_model_spec
from agentflow_core.models.agent_lab_recommendations import AgentLabFeedback
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
from agentflow_core.models.tool_data import ToolData
from agentflow_core.request_snapshots.llm_request_snapshot_service import RequestSnapshot
from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext
from agentflow_core.workers.agent_lab_recommendations import MAX_RECOMMENDATION_EVIDENCE_CHARS
from tests.fixtures.agent_lab_session_store import serve_agent_lab_sessions
from tests.fixtures.principals import authenticated_principal_fixture


def _test_principal():
    return authenticated_principal_fixture(user_id="agent-lab-policy-user", tenant_name="tenant-1")


def _session_with_seed() -> ConversationData:
    return ConversationData(
        id="lab-session",
        owner_user_id="user-1",
        title="Agent Lab",
        origin_type="agent_lab",
        metadata={
            "agent_lab": {
                "candidates": [
                    {
                        "id": "agent-1",
                        "kind": "agent",
                        "agent_id": "agent-1",
                        "name": "Test Agent",
                        "display_name": "Test Agent",
                        "conversation_id": "agent-1-conversation",
                    }
                ],
                "source_seed": {
                    "source_conversation_id": "source-conversation",
                    "source_assistant_part_id": "assistant-candidate",
                    "source_user_part_id": "user-candidate",
                    "source_agent_id": "agent-1",
                },
            }
        },
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )


_TOOL_DEFINITION = {
    "type": "function",
    "function": {"name": "search", "parameters": {"type": "object"}},
}
_TRUNCATION_MARKER = re.compile(r"\.\.\.<truncated (\d+) chars>$")


@pytest.fixture(autouse=True)
def resource_read_boundary(monkeypatch):
    monkeypatch.setattr("agentflow_core.app.endpoints.agent_lab_evidence.AgentDefinitionStore", lambda db: db)
    monkeypatch.setattr("agentflow_core.app.candidate_config.AgentDefinitionStore", lambda db: db)

    async def options(db, agent_id):
        skill_ids, artifact_ids = set(await db.get_skills(agent_id)), set(await db.get_artifacts(agent_id))
        return AgentLabResourceCatalog(
            skill_ids,
            artifact_ids,
            [row for row in await db.list_db_skills() if row["id"] in skill_ids],
            [row for row in await db.list_db_artifacts() if row["id"] in artifact_ids],
        )

    async def ids(db, agent_id):
        catalog = await options(db, agent_id)
        return {row["id"] for row in catalog.skills}, {row["id"] for row in catalog.artifacts}

    async def tools(tool_ids):
        return [
            tool for tool in await agent_lab_evidence.ToolService.list_tools(include_system=True) if tool.id in tool_ids
        ]

    monkeypatch.setattr(agent_lab_evidence, "get_agent_lab_resource_options", options)
    monkeypatch.setattr(candidate_config, "get_agent_lab_available_resource_ids", ids)
    monkeypatch.setattr(agent_lab_evidence.ToolService, "list_tools_by_ids", tools)


def _source_user(*, seq: int) -> ConversationPartData:
    return ConversationPartData(
        conversation_id="source-conversation",
        id="user-candidate",
        part_type="user",
        content="The request that produced the disliked answer",
        seq=seq,
    )


def _source_assistant(*, seq: int) -> ConversationPartData:
    return ConversationPartData(
        conversation_id="source-conversation",
        id="assistant-candidate",
        part_type="agent_text",
        content="The answer the user sent to Lab",
        seq=seq,
        call_id="call-source",
    )


def _stored_request(usage_event_key: str, *, call_id: str = "call-source", **fields) -> RequestSnapshot:
    """A stored request of the source conversation, as the snapshot reader returns it."""
    return RequestSnapshot(
        **{
            "usage_event_key": usage_event_key,
            "call_id": call_id,
            "conversation_id": "source-conversation",
            "created_at": datetime(2026, 10, 12, 12, 0, 3, tzinfo=timezone.utc),
            "params": {"model": "openai/gpt-5.4"},
            "system_hash": "ab" * 32,
            "tools_hash": None,
            "system": [],
            "tools": None,
            "messages_hash": "cd" * 32,
            "reconstructed_messages": [],
            "reconstructed_messages_hash": "cd" * 32,
            "capture_reason": None,
            "fidelity": "unknown",
            **fields,
        }
    )


def _observed(stored: RequestSnapshot) -> dict:
    """The evidence form of a stored request: every field, with its timestamp as ISO text."""
    return {**asdict(stored), "created_at": stored.created_at.isoformat()}


def _install_evidence_sources(
    monkeypatch,
    *,
    source_user,
    source_assistant,
    transcript,
    trace,
    assigned_tool_definitions=None,
    stored_requests=(),
) -> list[str]:
    """Serve the evidence reads; returns the usage event keys whose stored requests were read in full."""
    source_conversation = _session_with_seed().model_copy(update={"id": "source-conversation", "agent_id": "agent-1"})
    if assigned_tool_definitions is None:
        definitions = {"search": _TOOL_DEFINITION}
        catalog = [
            ToolData(
                is_public=True,
                id="tool-1",
                name="search",
                description="Search records",
                function_code=None,
                source="custom",
                created_at=datetime(2026, 1, 1),
            ),
            ToolData(
                is_public=True,
                id="tool-2",
                name="unassigned",
                description="Must not be exposed",
                function_code=None,
                source="custom",
                created_at=datetime(2026, 1, 1),
            ),
        ]
        assigned_ids = ["tool-1"]
    else:
        definitions = {definition["function"]["name"]: definition for definition in assigned_tool_definitions}
        catalog = [
            ToolData(
                is_public=True,
                id=f"tool-{name}",
                name=name,
                description=f"The {name} tool",
                function_code=None,
                source="custom",
                created_at=datetime(2026, 1, 1),
            )
            for name in definitions
        ]
        assigned_ids = [tool.id for tool in catalog]

    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(
                id="agent-1",
                name="Test Agent",
                llm_config={"model": "openai/gpt-5.4"},
                memory_policy=SimpleNamespace(model_dump=lambda: {}),
                model_dump=lambda **_kwargs: {
                    "id": "agent-1",
                    "name": "Test Agent",
                    "llm_config": {"model": "openai/gpt-5.4"},
                    "memory_policy": {},
                },
            )

        async def list_db_skills(self):
            return []

        async def list_db_artifacts(self):
            return []

        async def get_skills(self, _agent_id):
            return []

        async def get_artifacts(self, _agent_id):
            return []

    async def get_conversation(conversation_id):
        return source_conversation if conversation_id == source_conversation.id else None

    async def get_part(part_id, *, conversation_id):
        assert conversation_id == source_conversation.id
        return {source_user.id: source_user, source_assistant.id: source_assistant}.get(part_id)

    async def get_parts(_conversation_id, **kwargs):
        assert kwargs["limit"] is None
        return transcript

    async def get_database():
        return FakeDb()

    async def require_access(*args, **kwargs):
        return None

    async def get_assignments(*args, **kwargs):
        return {
            "agent-1": SimpleNamespace(tool_ids=assigned_ids, tool_count=len(assigned_ids)),
        }

    async def get_trace(_conversation_id, *, call_ids, min_seq, max_seq):
        assert min_seq == source_user.seq - 1 and max_seq == source_assistant.seq
        return copy.deepcopy(trace)

    async def get_execution_metrics(_conversation_id, *, call_ids):
        return [
            SimpleNamespace(
                model_dump=lambda **_kwargs: {
                    "call_id": "call-2",
                    "total_cost": 0.02,
                    "duration_ms": 1400,
                    "custom_metrics": {"primary_context_usage_percentage": 42.0},
                }
            )
        ]

    class FakePromptConfigService:
        async def get_effective_prompt_config(self, **_kwargs):
            return {"block_ids": [], "custom_instructions": None}

    monkeypatch.setattr(agent_lab_evidence, "get_database", get_database)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation", get_conversation)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation_part", get_part)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation_parts", get_parts)
    monkeypatch.setattr(agent_lab_evidence, "require_conversation_access", require_access)
    monkeypatch.setattr(agent_lab_session_state, "require_conversation_access", require_access)
    monkeypatch.setattr(agent_lab_evidence, "get_active_agent_tool_assignments", get_assignments)
    monkeypatch.setattr("agentflow_core.app.candidate_config.get_active_agent_tool_assignments", get_assignments)
    monkeypatch.setattr(agent_lab_evidence, "get_conversation_trace", get_trace)
    read_keys: list[str] = []

    async def read_stored_requests(usage_event_keys):
        read_keys.extend(usage_event_keys)
        return {
            stored.usage_event_key: stored for stored in stored_requests if stored.usage_event_key in usage_event_keys
        }

    async def no_private_artifacts(_conversation_id):
        return ArtifactPrivacyContext(frozenset(), frozenset(), {}, frozenset())

    monkeypatch.setattr(conversation_trace_service, "get_request_snapshots_by_usage_event_keys", read_stored_requests)
    monkeypatch.setattr(conversation_trace_service, "load_artifact_privacy_context", no_private_artifacts)
    monkeypatch.setattr(agent_lab_evidence.ExecutionService, "get_conversation_metrics", get_execution_metrics)
    monkeypatch.setattr(
        agent_lab_evidence, "get_prompt_config_service", AsyncMock(return_value=FakePromptConfigService())
    )
    monkeypatch.setattr(agent_lab_evidence, "load_agent_prompt_block_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        agent_lab_evidence,
        "tenant_model_payloads",
        AsyncMock(
            return_value=[
                {"id": "openai/gpt-5.4", "available": True},
                {"id": "xai/grok-4.3", "available": False},
            ]
        ),
    )
    monkeypatch.setattr(agent_lab_evidence, "get_model_spec", get_code_model_spec)
    monkeypatch.setattr(agent_lab_evidence.ToolService, "list_tools", AsyncMock(return_value=catalog))
    monkeypatch.setattr(
        agent_lab_session_state,
        "tool_runtime_from_data",
        lambda tool: SimpleNamespace(get_tool_definition=lambda: definitions[tool.name]),
    )
    return read_keys


async def _build_evidence():
    return await agent_lab_evidence._build_agent_lab_recommendation_evidence(
        conversation=_session_with_seed(),
        feedback=AgentLabFeedback(text="The answer was too vague."),
        current_user=authenticated_principal_fixture(user_id="user-1", tenant_name="tenant-1"),
    )


async def test_recommendation_evidence_keeps_exact_source_parts_beyond_transcript_window(monkeypatch):
    source_user = _source_user(seq=151)
    source_assistant = _source_assistant(seq=152)
    transcript = [
        ConversationPartData(
            conversation_id="source-conversation",
            id=f"part-{index}",
            part_type="user" if index % 2 == 0 else "agent_text",
            content=f"visible part {index}",
            seq=index,
            output_data=None,
            error_info=None,
        )
        for index in range(150)
    ]
    trace = {
        "conversation_id": "source-conversation",
        "call_count": 4,
        "calls": [
            {
                "call_id": "call-source",
                "usage_event_key": "usage-before-tool",
                "usage": {"success": True, "created_at": "2026-10-12T12:00:00+00:00"},
                "request_snapshot_metadata": {"usage_event_key": "usage-before-tool"},
            },
            {
                "call_id": "call-other",
                "usage_event_key": "usage-other",
                "usage": {"success": False},
                "request_snapshot_metadata": {"usage_event_key": "usage-other"},
            },
            {
                "call_id": "call-source",
                "usage_event_key": "usage-failed",
                "usage": {"success": False},
                "request_snapshot_metadata": {"usage_event_key": "usage-failed"},
            },
            {
                "call_id": "call-source",
                "usage_event_key": "usage-source",
                "usage": {"success": True, "created_at": "2026-10-12T12:00:03+00:00"},
                "request_snapshot_metadata": {"usage_event_key": "usage-source"},
            },
        ],
    }
    source_request = _stored_request(
        "usage-source",
        request_messages=[{"role": "user", "content": "The source call"}],
        # Large enough to be referenced if repeats were collapsed in evidence that fits.
        system=[{"role": "system", "content": "Follow the operator policy. " * 25}],
        tools=[_TOOL_DEFINITION],
        params={"model": "openai/gpt-5.4", "temperature": 0.2},
    )
    read_keys = _install_evidence_sources(
        monkeypatch,
        source_user=source_user,
        source_assistant=source_assistant,
        transcript=transcript,
        trace=trace,
        stored_requests=[
            _stored_request("usage-before-tool", request_messages=[{"role": "user", "content": "Before the tool"}]),
            _stored_request("usage-failed", request_messages=[{"role": "user", "content": "The failed attempt"}]),
            source_request,
        ],
    )

    snapshot = await _build_evidence()

    assert snapshot.source_user_part_id == source_user.id
    assert snapshot.source_assistant_part_id == source_assistant.id
    assert len(snapshot.messages) == 152
    assert {message.part_id for message in snapshot.messages[-2:]} == {
        source_user.id,
        source_assistant.id,
    }
    assert snapshot.messages[-2].focus == "user"
    assert snapshot.messages[-1].focus == "assistant"
    assert snapshot.source_trace["conversation_id"] == "source-conversation"
    assert snapshot.source_trace["execution_metrics"][0]["total_cost"] == 0.02
    assert snapshot.source_trace["execution_metrics"][0]["custom_metrics"]["primary_context_usage_percentage"] == 42.0
    assert read_keys == ["usage-source"]
    assert snapshot.observed_request_snapshot == _observed(source_request)
    assert snapshot.observed_request_snapshot_status == "available"
    assert snapshot.available_options["tools"][0]["definition"] == _TOOL_DEFINITION
    assert [tool["id"] for tool in snapshot.available_options["tools"]] == ["tool-1"]
    assert snapshot.available_options["models"] == ["openai/gpt-5.4"]
    assert snapshot.available_options["model_details"]["openai/gpt-5.4"]["supported_reasoning_efforts"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
    ]


async def test_generation_conflict_identifies_the_active_job_without_starting_another(monkeypatch):
    from fastapi import Request

    from agentflow_core.app.api_errors import ApiError

    conversation = _session_with_seed()
    conversation.metadata["agent_lab"]["auto"] = {
        "mode": "auto",
        "attempt": {"id": "active-attempt", "job_id": "active-job", "status": "processing"},
        "proposals": [],
    }
    require_access = serve_agent_lab_sessions(monkeypatch, conversation)
    monkeypatch.setattr(agent_lab_sessions, "require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(agent_lab, "expire_agent_lab_recommendation_if_stale", AsyncMock(return_value=False))
    enqueue = AsyncMock()
    monkeypatch.setattr(agent_lab, "enqueue_agent_lab_recommendation", enqueue)
    with pytest.raises(ApiError) as failure:
        await agent_lab.generate_agent_lab_recommendations(
            agent_lab.AgentLabRecommendationRequest(feedback=AgentLabFeedback(text="New feedback")),
            Request({"type": "http", "headers": []}),
            conversation.id,
            _test_principal(),
        )
    assert failure.value.status_code == 409
    assert {"code": failure.value.code, "message": failure.value.message, "details": failure.value.details} == {
        "code": "agent_lab_recommendation_in_progress",
        "message": "Recommendations are already being generated",
        "details": {"attempt_id": "active-attempt"},
    }
    enqueue.assert_not_awaited()
    require_access.assert_awaited_once_with(conversation.id, _test_principal().user_id, required_access_level="editor")
    assert agent_lab.agent_lab_auto_state(conversation).attempt.id == "active-attempt"


def _assert_truncated_prefix_of(original: str, bounded: str) -> None:
    marker = _TRUNCATION_MARKER.search(bounded)
    assert marker is not None
    kept = bounded[: marker.start()]
    assert original.startswith(kept)
    assert int(marker.group(1)) == len(original) - len(kept)


@pytest.mark.parametrize("winning_status", ["queued", "processing", "completed"])
async def test_generation_losing_the_start_race_identifies_only_an_active_winner(monkeypatch, winning_status):
    """A stale start must resume the winning job without replacing its feedback or enqueueing twice."""
    from fastapi import Request

    from agentflow_core.app.api_errors import ApiError

    conversation = _session_with_seed()
    conversation.metadata["agent_lab"]["auto"] = {"mode": "auto", "proposals": []}
    winner = copy.deepcopy(conversation)
    winner.metadata["agent_lab"]["auto"] = {
        "mode": "auto",
        "feedback": {"text": "Winning feedback"},
        "attempt": {"id": "winning-attempt", "job_id": "winning-job", "status": winning_status},
        "proposals": [],
    }
    source_user, source_assistant = _source_user(seq=1), _source_assistant(seq=2)
    _install_evidence_sources(
        monkeypatch,
        source_user=source_user,
        source_assistant=source_assistant,
        transcript=[source_user, source_assistant],
        trace={"conversation_id": "source-conversation", "call_count": 0, "calls": []},
    )
    read_source_conversation = agent_lab.ConversationService.get_conversation
    session_reads = iter([conversation, winner])

    async def get_conversation(conversation_id):
        if conversation_id == conversation.id:
            return next(session_reads)
        return await read_source_conversation(conversation_id)

    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation", get_conversation)
    monkeypatch.setattr(agent_lab_sessions, "require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(agent_lab, "get_execution_principal", AsyncMock(return_value=_test_principal()))
    monkeypatch.setattr(SystemEventStore, "add_system_event_part", AsyncMock())
    persist = AsyncMock(side_effect=ValueError("Concurrent state change"))
    monkeypatch.setattr(agent_lab, "update_agent_lab_auto_state", persist)
    cleanup, enqueue = AsyncMock(), AsyncMock()
    monkeypatch.setattr(agent_lab, "remove_agent_lab_recommendation_evidence", cleanup)
    monkeypatch.setattr(agent_lab, "enqueue_agent_lab_recommendation", enqueue)

    with pytest.raises(ApiError) as failure:
        await agent_lab.generate_agent_lab_recommendations(
            agent_lab.AgentLabRecommendationRequest(feedback=AgentLabFeedback(text="Unsubmitted feedback")),
            Request({"type": "http", "headers": []}),
            conversation.id,
            _test_principal(),
        )

    assert failure.value.status_code == 409
    if winning_status == "completed":
        assert (failure.value.code, failure.value.message) == (
            "agent_lab_recommendation_revision_conflict",
            "This recommendation changed; reload and try again",
        )
    else:
        assert isinstance(failure.value, ApiError)
        assert {"code": failure.value.code, "message": failure.value.message, "details": failure.value.details} == {
            "code": "agent_lab_recommendation_in_progress",
            "message": "Recommendations are already being generated",
            "details": {"attempt_id": "winning-attempt"},
        }
    enqueue.assert_not_awaited()
    cleanup.assert_awaited_once()
    assert cleanup.await_args.args[2] != "winning-job"
    current = agent_lab.agent_lab_auto_state(winner)
    assert current.attempt.id == "winning-attempt"
    assert current.feedback.text == "Winning feedback"


async def test_recommendation_evidence_fits_the_budget_when_a_large_tool_result_repeats_across_the_trace(
    monkeypatch,
):
    # A ~140K get_url_context result is repeated in the transcript, the trace's tool part,
    # and the observed request. At a 100K per-string cap that is ~300K of evidence.
    page = "".join(f'Section {index}: "Revenue" rose {index % 7}% year over year.\n' for index in range(2_800))
    tool_output = {"url": "https://example.com/annual-report", "content": page}
    tool_text = json.dumps(tool_output, ensure_ascii=False)
    source_user = _source_user(seq=1)
    source_assistant = _source_assistant(seq=4)
    tool_response = ConversationPartData(
        conversation_id="source-conversation",
        id="tool-response-1",
        part_type="tool_response",
        content=None,
        seq=2,
        output_data=tool_output,
        error_info=None,
    )
    user_message = {"role": "user", "content": source_user.content}
    tool_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "tool-call-1",
                "type": "function",
                "function": {"name": "get_url_context", "arguments": '{"url": "https://example.com/annual-report"}'},
            }
        ],
    }
    tool_message = {"role": "tool", "tool_call_id": "tool-call-1", "content": tool_text}
    follow_up = {"role": "assistant", "content": "Checking the revenue figures."}

    source_request = _stored_request(
        "usage-source",
        request_messages=[user_message, tool_call, tool_message, follow_up],
        params={"model": "openai/gpt-5.4", "temperature": 0.2},
    )
    trace = {
        "conversation_id": "source-conversation",
        "call_count": 4,
        "calls": [
            {
                "call_id": "call-tool",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-tool"},
                "child_parts": [{"id": tool_response.id, "part_type": "tool_response", "output_data": tool_output}],
            },
            {
                "call_id": "call-follow-up",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-follow-up"},
            },
            {
                "call_id": "call-source",
                "usage": {"success": False},
                "request_snapshot_metadata": {"usage_event_key": "usage-failed"},
            },
            {
                "call_id": "call-source",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-source"},
            },
        ],
    }
    _install_evidence_sources(
        monkeypatch,
        source_user=source_user,
        source_assistant=source_assistant,
        transcript=[source_user, tool_response, source_assistant],
        trace=trace,
        stored_requests=[source_request],
    )

    snapshot = await _build_evidence()

    assert len(snapshot.model_dump_json()) <= MAX_RECOMMENDATION_EVIDENCE_CHARS
    assert [(message.role, message.part_id) for message in snapshot.messages] == [
        ("user", source_user.id),
        ("tool", tool_response.id),
        ("assistant", source_assistant.id),
    ]
    assert snapshot.messages[0].content == source_user.content
    assert snapshot.messages[2].content == source_assistant.content
    _assert_truncated_prefix_of(tool_text, snapshot.messages[1].content)
    _assert_truncated_prefix_of(tool_text, snapshot.observed_request_snapshot["request_messages"][2]["content"])
    _assert_truncated_prefix_of(page, snapshot.source_trace["calls"][0]["child_parts"][0]["output_data"]["content"])


async def test_recommendation_evidence_references_repeated_request_snapshot_values_to_fit_the_budget(monkeypatch):
    # Shaped like a real MainAgent request: the observed request carries the agent's 52 tool
    # definitions (in tools, provider_request, and params.provider_request), its system prompt,
    # and the prior messages, and the same definitions are the assigned tool options; a tool call
    # is logged as two usage events that share child parts. Even at the smallest string cap the
    # repeated values overflow the budget, while each is only ever needed once.
    tool_definitions = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{index}",
                "description": f"Tool {index} " + "does one bounded job for the agent. " * 16,
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"field_{field}": {"type": "string", "description": f"Field {field} of tool {index}."}
                        for field in range(8)
                    },
                    "required": ["field_0"],
                },
            },
        }
        for index in range(52)
    ]
    provider_tools = [{"type": "function", **definition["function"]} for definition in tool_definitions]
    system_prompt = "".join(f"Rule {index}: follow the operator policy for this case.\n" for index in range(500))
    pages = {f"https://example.com/page-{index}": f"Page {index} body. " * 900 for index in range(10)}
    tool_text = json.dumps(pages, ensure_ascii=False)
    first_user = ConversationPartData(
        conversation_id="source-conversation", id="user-1", part_type="user", content="Read these pages.", seq=1
    )
    tool_response = ConversationPartData(
        conversation_id="source-conversation",
        id="tool-response-1",
        part_type="tool_response",
        content=None,
        seq=2,
        output_data=pages,
        error_info=None,
    )
    first_answer = ConversationPartData(
        conversation_id="source-conversation",
        id="assistant-1",
        part_type="agent_text",
        content="Summary of the pages.",
        seq=3,
    )
    source_user = _source_user(seq=4)
    source_assistant = _source_assistant(seq=5)
    tool_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "tool_0", "arguments": "{}"}}],
    }

    def request_snapshot(messages):
        system = [{"role": "system", "content": system_prompt}]
        provider_request = {"model": "openai/gpt-5.4", "input": messages, "tools": provider_tools}
        return _stored_request(
            "usage-source",
            params={"model": "openai/gpt-5.4", "temperature": 0.2, "provider_request": provider_request},
            system=system,
            tools=tool_definitions,
            request_messages=[*system, *messages],
            reconstructed_messages=[*system, *messages],
            provider_request=provider_request,
        )

    history = [
        {"role": "user", "content": first_user.content},
        tool_call,
        {"role": "tool", "tool_call_id": "call-1", "content": tool_text},
    ]
    tool_parts = [{"id": tool_response.id, "part_type": "tool_response", "output_data": pages}]
    source_request = request_snapshot(
        [
            *history,
            {"role": "assistant", "content": first_answer.content},
            {"role": "user", "content": source_user.content},
        ]
    )
    trace = {
        "conversation_id": "source-conversation",
        "call_count": 3,
        "calls": [
            {
                "call_id": "call-tool",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-tool-1"},
                "child_parts": tool_parts,
            },
            {
                "call_id": "call-tool",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-tool-2"},
                "child_parts": tool_parts,
            },
            {
                "call_id": "call-source",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-source"},
            },
        ],
    }
    _install_evidence_sources(
        monkeypatch,
        source_user=source_user,
        source_assistant=source_assistant,
        transcript=[first_user, tool_response, first_answer, source_user, source_assistant],
        trace=trace,
        assigned_tool_definitions=tool_definitions,
        stored_requests=[source_request],
    )

    snapshot = await _build_evidence()

    assert len(snapshot.model_dump_json()) <= MAX_RECOMMENDATION_EVIDENCE_CHARS
    observed = snapshot.observed_request_snapshot
    assert observed["tools"] == tool_definitions
    assert observed["params"]["provider_request"] == "<same as observed_request_snapshot.provider_request>"
    assert observed["request_messages"] == "<same as observed_request_snapshot.reconstructed_messages>"
    calls = snapshot.source_trace["calls"]
    assert calls[1]["child_parts"] == "<same as source_trace.calls[0].child_parts>"
    assert [tool["definition"] for tool in snapshot.available_options["tools"]] == [
        f"<same as observed_request_snapshot.tools[{index}]>" for index in range(52)
    ]
    assert [message.content for message in snapshot.messages if message.focus] == [
        source_user.content,
        source_assistant.content,
    ]


async def test_recommendation_evidence_too_large_at_every_cap_is_unprocessable(monkeypatch):
    # 300 messages still exceed the evidence budget when each is cut to the smallest string cap.
    transcript = [
        ConversationPartData(
            conversation_id="source-conversation",
            id=f"part-{index}",
            part_type="user" if index % 2 == 0 else "agent_text",
            content="x" * 5_000,
            seq=index,
            output_data=None,
            error_info=None,
        )
        for index in range(300)
    ]
    trace = {
        "conversation_id": "source-conversation",
        "call_count": 1,
        "calls": [
            {
                "call_id": "call-source",
                "usage": {"success": True},
                "request_snapshot_metadata": {"usage_event_key": "usage-source"},
            }
        ],
    }
    _install_evidence_sources(
        monkeypatch,
        source_user=_source_user(seq=300),
        source_assistant=_source_assistant(seq=301),
        transcript=transcript,
        trace=trace,
        stored_requests=[_stored_request("usage-source", request_messages=[])],
    )

    with pytest.raises(HTTPException) as exc_info:
        await _build_evidence()

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "The observable conversation is too large to analyze automatically"


@pytest.mark.parametrize("format_type", ["json_object", "json_schema"])
@pytest.mark.parametrize("target_model", ["openai/gpt-5.4-mini", "openai/gpt-6.1-sol"])
async def test_model_recommendation_override_preserves_inherited_format_when_tenant_validated(
    monkeypatch, format_type, target_model
):
    from agentflow_core.resource_catalog import RuntimeResourceCatalog

    monkeypatch.setattr(
        "agentflow_core.runtime_resources.composition.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    from agentflow_core.model_requests.response_formats import strict_json_schema

    response_format = (
        {"type": "json_object"}
        if format_type == "json_object"
        else strict_json_schema("answer", {"answer": {"type": "string"}}, ["answer"])
    )

    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(
                llm_config={
                    "model": "openai/gpt-5.4",
                    "temperature": 0.2,
                    "response_format": response_format,
                    "reasoning": {"mode": "effort", "effort": "low"},
                }
            )

        async def list_db_skills(self):
            return []

        async def list_db_artifacts(self):
            return []

        async def get_skills(self, _agent_id):
            return []

        async def get_artifacts(self, _agent_id):
            return []

    principal = _test_principal()

    async def resolve_model(*args, **kwargs):
        assert kwargs["principal"] is principal
        assert kwargs["allow_fallback"] is False
        assert kwargs["require_json_object"] is (format_type == "json_object")
        assert kwargs["require_json_schema"] is (format_type == "json_schema")
        return SimpleNamespace(model=target_model, policy=SimpleNamespace(mode="platform"))

    monkeypatch.setattr(candidate_config, "resolve_tenant_model", resolve_model)
    monkeypatch.setattr(agent_lab_evidence.ToolService, "list_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_lab_evidence, "get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.get_active_agent_tool_assignments", AsyncMock(return_value={})
    )

    resolved = await agent_lab.resolve_candidate_overrides(
        CandidateConfigOverrides(
            runtime_overrides={
                "model": "openai/gpt-5.4",
                "response_format": None,
                "reasoning": {"mode": "effort", "effort": "high"},
            }
        ),
        db=FakeDb(),
        agent_id="agent-1",
        tenant_id="tenant-1",
        principal=principal,
        runtime_defaults={
            "model": "openai/gpt-5.4-mini",
            "temperature": 1.0,
            "response_format": response_format,
            "reasoning": {"mode": "effort", "effort": "medium"},
        },
    )

    runtime = resolved.runtime_values()
    assert runtime["model"] == target_model
    assert runtime["reasoning"] == {"mode": "effort", "effort": "high"}
    assert "reasoning_effort" not in runtime


async def test_recommendation_resources_require_exact_assigned_ids(monkeypatch):
    from agentflow_core.resource_catalog import RuntimeResourceCatalog

    monkeypatch.setattr(
        "agentflow_core.runtime_resources.composition.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[SimpleNamespace(id="skill-1")], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[SimpleNamespace(id="skill-1")], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[SimpleNamespace(id="skill-1")], artifacts=[])),
    )

    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(llm_config={"model": "openai/gpt-5.4", "temperature": 0.2})

        async def list_db_skills(self):
            return [{"id": "skill-1", "name": "Grounding"}]

        async def list_db_artifacts(self):
            return []

        async def get_skills(self, _agent_id):
            return ["skill-1"]

        async def get_artifacts(self, _agent_id):
            return []

    async def resolve_model(*_args, **_kwargs):
        return SimpleNamespace(model="openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))

    monkeypatch.setattr(candidate_config, "resolve_tenant_model", resolve_model)
    monkeypatch.setattr(
        agent_lab_evidence.ToolService,
        "list_tools",
        AsyncMock(
            return_value=[ToolData(is_public=True, id="tool-1", name="Search", description=None, function_code=None)]
        ),
    )
    monkeypatch.setattr(
        candidate_config,
        "get_active_agent_tool_assignments",
        AsyncMock(return_value={"agent-1": SimpleNamespace(tool_ids=["tool-1"])}),
    )

    with pytest.raises(HTTPException, match="unknown skills"):
        await agent_lab.resolve_candidate_overrides(
            CandidateConfigOverrides(skills=["Grounding"]),
            db=FakeDb(),
            agent_id="agent-1",
            tenant_id="tenant-1",
            principal=_test_principal(),
        )


async def test_prompt_block_resolution_preserves_optional_fields_for_change_contract(monkeypatch):
    from agentflow_core.resource_catalog import RuntimeResourceCatalog

    monkeypatch.setattr(
        "agentflow_core.runtime_resources.composition.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )

    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(llm_config={"model": "openai/gpt-5.4"})

        async def list_db_skills(self):
            return []

        async def list_db_artifacts(self):
            return []

        async def get_skills(self, _agent_id):
            return []

        async def get_artifacts(self, _agent_id):
            return []

    monkeypatch.setattr(
        candidate_config,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))),
    )
    monkeypatch.setattr(candidate_config, "build_llm_config", lambda config, **_kwargs: config)
    monkeypatch.setattr(agent_lab_evidence.ToolService, "list_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_lab_evidence, "get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.get_active_agent_tool_assignments", AsyncMock(return_value={})
    )

    resolved = await agent_lab.resolve_candidate_overrides(
        CandidateConfigOverrides(
            prompt_blocks=[
                {
                    "name": "evidence_tightening",
                    "description": "Use only confirmed evidence.",
                    "message": "system",
                    "type": "static",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": ["evidence"],
                    "order": 65,
                    "body": "Use only confirmed evidence.",
                    "enabled": True,
                }
            ]
        ),
        db=FakeDb(),
        agent_id="agent-1",
        tenant_id="tenant-1",
        principal=_test_principal(),
    )

    assert resolved.resource_values()["prompt_blocks"] == [
        {
            "name": "evidence_tightening",
            "description": "Use only confirmed evidence.",
            "message": "system",
            "type": "static",
            "mode": "cached",
            "scope": "conversation",
            "tags": ["evidence"],
            "order": 65,
            "body": "Use only confirmed evidence.",
            "enabled": True,
        }
    ]


@pytest.mark.parametrize("missing_final_snapshot,tied", [(False, False), (True, False), (False, True)])
async def test_response_snapshot_reads_final_root_provider_request_and_omits_missing_or_tied_evidence(
    monkeypatch, missing_final_snapshot, tied
):
    earlier = {
        "call_id": "root",
        "usage": {"success": True, "created_at": "2026-10-12T12:00:00+00:00"},
        "request_snapshot_metadata": {"usage_event_key": "usage-before-tool"},
    }
    final = {
        "call_id": "root",
        "usage": {"success": True, "created_at": "2026-10-12T12:00:00+00:00" if tied else "2026-10-12T12:00:03+00:00"},
        "request_snapshot_metadata": None if missing_final_snapshot else {"usage_event_key": "usage-final"},
    }
    stored = _stored_request("usage-final", call_id="root")
    read = AsyncMock(return_value={"usage-final": stored})
    monkeypatch.setattr(conversation_trace_service, "get_request_snapshots_by_usage_event_keys", read)
    monkeypatch.setattr(
        conversation_trace_service,
        "load_artifact_privacy_context",
        AsyncMock(return_value=ArtifactPrivacyContext(frozenset(), frozenset(), {}, frozenset())),
    )

    observed = await agent_lab_evidence._source_response_request_snapshot(
        {"calls": [final, earlier]}, "source-conversation", "root"
    )

    if missing_final_snapshot or tied:
        assert observed is None
        read.assert_not_awaited()
    else:
        assert observed == _observed(stored)
        read.assert_awaited_once_with(("usage-final",))
