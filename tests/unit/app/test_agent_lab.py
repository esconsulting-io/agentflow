"""Lab DTO, historical-data and projection edges not replaced by PostgreSQL workflows.

Candidate writes/repeated slots and catalog visibility/counts live in the named
integration suites; see docs/agent-lab-provenance.md for regression ownership.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException, Request
from pydantic import ValidationError
import pytest

from app import agent_lab_sessions
from app.endpoints.agent_lab import (
    _PROMPT_MAX_CHARS,
    AgentLabCandidate,
    AgentLabCreateMessageRequest,
    AgentLabCreateSessionRequest,
    AgentLabExperimentCandidate,
    AgentLabMessage,
    AgentLabMessageResponse,
    AgentLabSeed,
    AgentLabSeedRequest,
    AgentLabUpdateCandidateOverridesRequest,
    _agent_lab_candidates,
    _agent_lab_should_auto_title,
    _agent_lab_tool_definition,
    _conversation_to_session,
    _create_seeded_agent_lab_message,
    _iso,
    _load_agent_lab_seed,
    _proposal_with_effective_config,
    _require_agent_lab_session,
    _require_configurable_agent_lab_session,
    _session_messages,
    create_agent_lab_message,
    get_agent_lab_session,
    remove_agent_lab_candidate,
    update_agent_lab_candidate_overrides,
)
from app.endpoints.shared import AgentRuntimeOverrides
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    ConversationData,
    ConversationPartData,
)
from framework.llm.reasoning import (
    ReasoningConfig,
    ReasoningNotSupportedError,
)
from framework.models.agent_lab_recommendations import AgentLabEffectiveConfig, AgentLabProposal
from framework.models.agent_models import AgentConfig
from framework.models.system_prompt_provenance import SystemPromptUse
from framework.services.agent_lab_conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_EXPERIMENT_ID_KEY,
    AGENT_LAB_METADATA_KEY,
    is_agent_lab_candidate_conversation,
    is_agent_lab_session_conversation,
)
from framework.services.agent_lab_reads import AgentLabCandidateData, AgentLabRunState
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments
from framework.services.tool_service import ToolData
from tests.fixtures.principals import authenticated_principal_fixture

agent_lab_origin_migration = importlib.import_module("migrations.versions.0104_agent_lab_origin_types")


def _http_request() -> Request:
    return Request({"type": "http", "method": "PATCH", "path": "/", "headers": []})


def _assignment_snapshots(**counts: int) -> dict[str, int]:
    return counts


@pytest.fixture
def message_transaction_boundary(monkeypatch):
    """PG owns the configuration lock/commit; these units own message projection and title orchestration."""
    from app.endpoints import agent_lab

    async def persist(conversation, **message):
        for key in ("principal", "request_id", "request_claims"):
            message.pop(key, None)
        return await agent_lab._persist_agent_lab_message(session_id=conversation.id, **message)

    monkeypatch.setattr(agent_lab, "_persist_current_agent_lab_message", persist)


@pytest.fixture(autouse=True)
def _canonical_assignment_reader(monkeypatch):
    monkeypatch.setattr("app.endpoints.agent_lab.get_system_prompt_uses", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "framework.services.agent_lab_source_changes.source_changes_for_session", AsyncMock(return_value=[])
    )
    monkeypatch.setattr("app.endpoints.agent_lab.source_changes_for_session", AsyncMock(return_value=[]))

    async def fake_get_database():
        return SimpleNamespace()

    async def fake_get_active_agent_tool_counts(_db, agent_ids=None):
        return _assignment_snapshots(**dict.fromkeys(agent_ids or [], 0))

    async def fake_get_active_agent_tool_assignments(_db, agent_ids=None):
        return {
            agent_id: ActiveAgentToolAssignments(agent_id=agent_id, agent_name=agent_id, tool_fingerprints=())
            for agent_id in agent_ids or []
        }

    monkeypatch.setattr("app.endpoints.agent_lab.get_database", fake_get_database)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_active_agent_tool_counts",
        fake_get_active_agent_tool_counts,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_active_agent_tool_assignments",
        fake_get_active_agent_tool_assignments,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_first_conversation_part_contents",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "app.agent_lab_sessions.available_agent_lab_agent_ids",
        AsyncMock(
            return_value={
                "agent-main",
                "agent-research",
                "agent-1",
                "agent-2",
                "agent-outside",
                "main",
                "research",
                "records",
                "renewals",
            }
        ),
    )


@dataclass(frozen=True)
class CandidateConversation:
    candidate_id: str
    conversation_id: str


def _agent_lab_metadata(**payload):
    candidates = payload.get(AGENT_LAB_CANDIDATES_KEY)
    if isinstance(candidates, list):
        payload[AGENT_LAB_CANDIDATES_KEY] = [
            {
                **candidate,
                "conversation_id": candidate.get("conversation_id", f"conversation-{candidate['id']}"),
            }
            if isinstance(candidate, dict) and candidate.get("id")
            else candidate
            for candidate in candidates
        ]
    return {AGENT_LAB_METADATA_KEY: payload}


def _is_agent_lab_candidate_metadata(metadata: dict[str, object]) -> bool:
    payload = metadata.get(AGENT_LAB_METADATA_KEY)
    return (
        isinstance(payload, dict)
        and isinstance(payload.get(AGENT_LAB_EXPERIMENT_ID_KEY), str)
        and isinstance(payload.get(AGENT_LAB_CANDIDATE_ID_KEY), str)
    )


def test_agent_lab_tool_evidence_uses_registered_definition_for_system_tools(monkeypatch):
    registered = SimpleNamespace(get_tool_definition=lambda: {"type": "function", "function": {"name": "search"}})
    with monkeypatch.context() as patch:
        patch.setattr("app.endpoints.agent_lab.tool_registry.get_tool", lambda _name: registered)
        patch.setattr(
            "app.endpoints.agent_lab.tool_runtime_from_data",
            lambda _tool: pytest.fail("system tool rows must not be rehydrated as executable tools"),
        )

        tool = ToolData(id="tool-search", name="search", description=None, function_code=None, source="system")

        assert _agent_lab_tool_definition(tool) == {
            "type": "function",
            "function": {"name": "search"},
        }


def test_approval_rewrites_prompt_block_change_to_effective_config() -> None:
    proposal = AgentLabProposal(
        id="prompt-blocks",
        title="Add a concise response block",
        hypothesis="The answer was too long.",
        changes=[
            {
                "path": "prompt_blocks",
                "operation": "add",
                "value": [{"name": "concise", "body": "Keep the answer concise."}],
                "rationale": "A scoped block should constrain response length.",
            }
        ],
        effective_config={
            "prompt_blocks": [{"name": "concise", "body": "Keep the answer concise."}],
        },
        expected_tradeoffs="May omit useful detail.",
    )
    effective_config = AgentLabEffectiveConfig(
        prompt_blocks=[
            {
                "name": "concise",
                "body": "Keep the answer concise.",
                "message": "user",
                "type": "static",
                "mode": "real_time",
                "scope": "turn",
                "tags": [],
                "enabled": True,
            }
        ]
    )

    updated = _proposal_with_effective_config(proposal, effective_config)

    assert AgentLabProposal.model_validate(updated.model_dump()) == updated
    assert updated.changes[0].value == effective_config.prompt_blocks


def test_approval_rewrites_all_change_values_to_effective_config() -> None:
    proposal = AgentLabProposal(
        id="temperature",
        title="Lower temperature",
        hypothesis="The answer was inconsistent.",
        changes=[
            {
                "path": "temperature",
                "operation": "replace",
                "value": 1.0,
                "rationale": "Lower sampling variance.",
            }
        ],
        effective_config={"runtime_overrides": {"temperature": 1.0}},
        expected_tradeoffs="May reduce variety.",
    )

    updated = _proposal_with_effective_config(
        proposal,
        AgentLabEffectiveConfig(runtime_overrides={"temperature": 0.2}),
    )

    assert updated.changes[0].value == 0.2
    assert AgentLabProposal.model_validate(updated.model_dump()) == updated


def test_agent_lab_experiment_and_candidate_classification_are_mutually_exclusive():
    conversation = ConversationData(
        id="conv_ambiguous",
        owner_user_id="auth0|user",
        title="Ambiguous Agent Lab row",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(candidates=[]),
        is_active=True,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )

    candidate = conversation.model_copy(
        update={
            "metadata": {
                AGENT_LAB_METADATA_KEY: {
                    AGENT_LAB_EXPERIMENT_ID_KEY: "conv_parent",
                    AGENT_LAB_CANDIDATE_ID_KEY: "candidate-main",
                }
            }
        }
    )
    assert is_agent_lab_session_conversation(conversation) is True
    assert is_agent_lab_candidate_conversation(conversation) is False
    assert is_agent_lab_session_conversation(candidate) is False
    assert is_agent_lab_candidate_conversation(candidate) is True


def test_agent_lab_classification_treats_conversation_fakes_without_origin_as_not_agent_lab():
    conversation = SimpleNamespace(id="conv_fake")

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_candidate_conversation(conversation) is False


def test_agent_lab_classification_requires_owned_metadata_key():
    conversation = SimpleNamespace(id="conv_agent_lab_untyped", origin_type=AGENT_LAB_ORIGIN_TYPE, metadata={})

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_candidate_conversation(conversation) is False


def test_agent_lab_classification_rejects_invalid_owned_metadata():
    session_conversation = SimpleNamespace(
        id="conv_empty_session",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={AGENT_LAB_METADATA_KEY: {}},
    )
    empty_lane_conversation = SimpleNamespace(
        id="conv_empty_lane",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(),
    )
    lane_without_session = SimpleNamespace(
        id="conv_lane_without_session",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_EXPERIMENT_ID_KEY: "conv_parent",
            }
        },
    )

    assert is_agent_lab_session_conversation(session_conversation) is False
    assert is_agent_lab_candidate_conversation(empty_lane_conversation) is False
    assert is_agent_lab_candidate_conversation(lane_without_session) is False


def test_agent_lab_classification_accepts_database_extra_metadata_shape():
    conversation = SimpleNamespace(
        id="conv_lane",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=object(),
        extra_metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_EXPERIMENT_ID_KEY: "conv_parent",
                AGENT_LAB_CANDIDATE_ID_KEY: "candidate-main",
            }
        },
    )

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_candidate_conversation(conversation) is True


def test_agent_lab_origin_downgrade_refuses_to_delete_existing_sessions(monkeypatch):
    class FakeResult:
        def scalar_one(self):
            return 2

    executed_statements = []

    def fake_execute(statement):
        executed_statements.append(str(statement))
        return FakeResult()

    monkeypatch.setattr(agent_lab_origin_migration.op, "get_bind", lambda: SimpleNamespace(execute=fake_execute))

    with pytest.raises(RuntimeError, match="2 Agent Lab conversation"):
        agent_lab_origin_migration._assert_no_agent_lab_conversations()

    assert executed_statements
    assert all("DELETE" not in statement.upper() for statement in executed_statements)


def test_agent_lab_origin_downgrade_guards_before_replacing_constraint(monkeypatch):
    class FakeResult:
        def scalar_one(self):
            return 1

    constraint_calls = []

    def fake_execute(_statement):
        return FakeResult()

    monkeypatch.setattr(agent_lab_origin_migration.op, "get_bind", lambda: SimpleNamespace(execute=fake_execute))
    monkeypatch.setattr(
        agent_lab_origin_migration.op,
        "drop_constraint",
        lambda *args, **kwargs: constraint_calls.append(("drop", args, kwargs)),
    )
    monkeypatch.setattr(
        agent_lab_origin_migration.op,
        "create_check_constraint",
        lambda *args, **kwargs: constraint_calls.append(("create", args, kwargs)),
    )

    with pytest.raises(RuntimeError, match="Agent Lab conversation"):
        agent_lab_origin_migration.downgrade()

    assert constraint_calls == []


def test_create_session_rejects_empty_candidate_selection():
    with pytest.raises(ValidationError):
        AgentLabCreateSessionRequest(candidate_ids=[])


@pytest.mark.parametrize("candidate_ids", [["a"], ["a", "b"], ["a", "b", "c", "d", "e", "f"]])
def test_create_session_accepts_up_to_six_candidates(candidate_ids):
    assert AgentLabCreateSessionRequest(candidate_ids=candidate_ids).candidate_ids == candidate_ids


def test_create_session_rejects_more_than_six_candidates():
    with pytest.raises(ValidationError, match="more than 6 candidates"):
        AgentLabCreateSessionRequest(candidate_ids=["a", "b", "c", "d", "e", "f", "g"])


def _mutation_candidate(
    candidate_id: str,
    agent_id: str | None = None,
    *,
    runtime_overrides: dict[str, object] | None = None,
) -> AgentLabCandidate:
    resolved_agent_id = agent_id or candidate_id
    return AgentLabCandidate(
        id=candidate_id,
        kind="agent",
        agent_id=resolved_agent_id,
        name=resolved_agent_id,
        display_name=resolved_agent_id.title(),
        tool_count=0,
        runtime_overrides=runtime_overrides,
    )


def _experiment_candidates(*items: tuple[str, str]) -> list[AgentLabExperimentCandidate]:
    return [
        AgentLabExperimentCandidate(
            id=candidate_id,
            kind="agent",
            agent_id=candidate_id,
            name=candidate_id,
            display_name=candidate_id,
            conversation_id=conversation_id,
        )
        for candidate_id, conversation_id in items
    ]


def _mutation_conversation(
    candidates: list[AgentLabCandidate],
    candidate_conversations: list[CandidateConversation],
    *,
    seeded: bool = True,
) -> ConversationData:
    source_seed = (
        {
            "source_conversation_id": "source-conv",
            "source_assistant_part_id": "assistant-part",
            "source_user_part_id": "user-part",
            "source_agent_id": candidates[0].agent_id,
        }
        if seeded
        else None
    )
    payload = _agent_lab_metadata(
        candidates=[
            {
                **candidate.model_dump(exclude={"tool_count", "is_available"}, exclude_none=True),
                "conversation_id": next(
                    item.conversation_id for item in candidate_conversations if item.candidate_id == candidate.id
                ),
            }
            for candidate in candidates
        ],
        **({"source_seed": source_seed} if source_seed else {}),
    )
    now = datetime.now(timezone.utc)
    return ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Compare agents",
        agent_id=candidates[0].agent_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=payload,
        created_at=now,
        updated_at=now,
        is_active=True,
    )


def _seed_message_part(lanes: list[dict[str, object]]) -> SimpleNamespace:
    return SimpleNamespace(
        id="seed-message",
        conversation_id="conv_lab",
        content="Original prompt",
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": "labmsg_seed",
            "responses": [{key: value for key, value in lane.items() if key != "conversation_id"} for lane in lanes],
        },
    )


async def test_candidate_mutations_reject_sent_prompts_and_original_seed_slot(monkeypatch):
    conversation = _mutation_conversation(
        [_mutation_candidate("main"), _mutation_candidate("research")],
        [
            CandidateConversation(candidate_id="main", conversation_id="lane-main"),
            CandidateConversation(candidate_id="research", conversation_id="lane-research"),
        ],
        seeded=False,
    )
    sent_part = _seed_message_part([])
    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=[sent_part]),
    )

    with pytest.raises(HTTPException) as sent_error:
        await _require_configurable_agent_lab_session("conv_lab", "auth0|user")
    assert sent_error.value.status_code == 409

    seeded_conversation = _mutation_conversation(
        [_mutation_candidate("main"), _mutation_candidate("research")],
        [
            CandidateConversation(candidate_id="main", conversation_id="lane-main"),
            CandidateConversation(candidate_id="research", conversation_id="lane-research"),
        ],
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_configurable_agent_lab_session",
        AsyncMock(
            return_value=(
                seeded_conversation,
                seeded_conversation.metadata[AGENT_LAB_METADATA_KEY],
                [],
            )
        ),
    )
    with pytest.raises(HTTPException) as baseline_error:
        await remove_agent_lab_candidate(
            "conv_lab",
            "main",
            authenticated_principal_fixture(
                user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
            ),
        )
    assert baseline_error.value.status_code == 409


def _strict_response_format() -> dict[str, object]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "lab_result",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        },
    }


def test_agent_lab_runtime_overrides_reject_non_strict_nested_object():
    response_format = _strict_response_format()
    response_format["json_schema"]["schema"]["properties"]["answer"] = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }

    with pytest.raises(ValidationError, match="additionalProperties"):
        AgentRuntimeOverrides(response_format=response_format)


def test_iso_rejects_missing_timestamp_and_interprets_naive_values_as_utc():
    with pytest.raises(HTTPException) as missing:
        _iso(None)
    assert missing.value.status_code == 409
    assert missing.value.detail == "The stored Lab record has no timestamp"

    assert _iso(datetime(2026, 6, 21, 12, 0, 0)) == "2026-06-21T12:00:00+00:00"


def test_iso_normalizes_aware_values_to_utc():
    value = datetime(2026, 6, 21, 8, 0, 0, tzinfo=timezone.utc)

    assert _iso(value) == "2026-06-21T08:00:00+00:00"


def test_conversation_to_session_reads_agent_lab_metadata():
    now = datetime.utcnow()
    session = _conversation_to_session(
        ConversationData(
            id="conv_lab",
            owner_user_id="auth0|user",
            title="Agent Lab",
            agent_id="agent-main",
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata={
                AGENT_LAB_METADATA_KEY: {
                    "candidates": [
                        {
                            "id": "agent-main",
                            "kind": "agent",
                            "agent_id": "agent-main",
                            "name": "MainAgent",
                            "display_name": "Main Agent",
                            "description": "",
                            "conversation_id": "conv_lane_main",
                        },
                        {
                            "id": "agent-research",
                            "kind": "sub_agent",
                            "agent_id": "agent-research",
                            "parent_agent_id": "agent-main",
                            "name": "ResearchAgent",
                            "display_name": "Research",
                            "description": "",
                            "conversation_id": "conv_lane_research",
                        },
                    ],
                }
            },
            created_at=now,
            updated_at=now,
            is_active=True,
        ),
        _assignment_snapshots(**{"agent-main": 3, "agent-research": 4}),
        available_agent_ids={"agent-main", "agent-research"},
    )

    assert session.id == "conv_lab"
    assert [candidate.display_name for candidate in session.candidates] == ["Main Agent", "Research"]
    assert [candidate.conversation_id for candidate in session.candidates] == [
        "conv_lane_main",
        "conv_lane_research",
    ]
    assert [candidate.is_available for candidate in session.candidates] == [True, True]
    assert session.read_only is False


async def test_unavailable_candidate_makes_session_read_only_and_blocks_writes(monkeypatch):
    candidates = [_mutation_candidate("active"), _mutation_candidate("deleted")]
    conversation = _mutation_conversation(
        candidates,
        [
            CandidateConversation(candidate_id="active", conversation_id="lane-active"),
            CandidateConversation(candidate_id="deleted", conversation_id="lane-deleted"),
        ],
        seeded=False,
    )
    monkeypatch.setattr(
        "app.agent_lab_sessions.available_agent_lab_agent_ids",
        AsyncMock(return_value={"active"}),
    )

    session = _conversation_to_session(
        conversation,
        {},
        available_agent_ids={"active"},
    )
    assert [candidate.is_available for candidate in session.candidates] == [True, False]
    assert session.read_only is True

    with pytest.raises(HTTPException, match="read-only"):
        await agent_lab_sessions.require_writable_agent_lab_session(conversation)


def test_conversation_to_session_caps_experiments_without_deleting_data():
    ids = ["main", "research", "records", "renewals", "tasks", "email", "meetings"]
    candidates = [_mutation_candidate(candidate_id) for candidate_id in ids]
    lanes = [
        CandidateConversation(
            candidate_id=candidate.id,
            conversation_id=f"lane-{candidate.id}",
        )
        for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=False)
    message = AgentLabMessage(
        id="labmsg-legacy",
        prompt="Compare the legacy runs",
        created_at="2026-08-21T00:00:00+00:00",
        responses=[
            AgentLabMessageResponse(
                candidate_id=candidate.id,
                message_id=f"lane-message-{candidate.id}",
                status="dispatch_pending",
            )
            for candidate in candidates
        ],
    )

    session = _conversation_to_session(
        conversation,
        {},
        messages=[message],
        available_agent_ids={candidate.agent_id for candidate in candidates[:-1]},
    )

    assert [candidate.id for candidate in session.candidates] == ids[:6]
    assert [lane.candidate_id for lane in session.messages[0].responses] == ids[:6]
    assert session.read_only is True
    assert [candidate.id for candidate in agent_lab_sessions.stored_candidates(conversation)] == ids


async def test_update_candidate_overrides_rejects_top_p_against_candidate_default_model(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=SimpleNamespace(llm_config={"model": "openai/gpt-5.4-mini"}))
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_agent_lab_session",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.get_database", AsyncMock(return_value=database))
    monkeypatch.setattr("app.endpoints.agent_lab.get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_agent_lab_available_resource_ids",
        AsyncMock(return_value=(set(), set())),
    )
    monkeypatch.setattr(
        "framework.services.runtime_resource_catalog.runtime_resource_catalog",
        AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.runtime_resource_catalog",
        AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))),
    )
    update_conversation = AsyncMock()
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.update_conversation",
        update_conversation,
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_agent_lab_candidate_overrides(
            AgentLabUpdateCandidateOverridesRequest(runtime_overrides=AgentRuntimeOverrides(top_p=0.8)),
            _http_request(),
            "conv_lab",
            "agent-main",
            authenticated_principal_fixture(
                user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
            ),
        )

    assert exc_info.value.status_code == 422
    assert "gpt-5.4-mini" in exc_info.value.detail
    assert "Top P" in exc_info.value.detail
    update_conversation.assert_not_awaited()


async def test_update_candidate_overrides_validates_top_p_against_effective_tenant_model(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=SimpleNamespace(llm_config={"model": "openai/gpt-5.4-mini"}))
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_agent_lab_session",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.get_database", AsyncMock(return_value=database))
    monkeypatch.setattr("app.endpoints.agent_lab.get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_agent_lab_available_resource_ids",
        AsyncMock(return_value=(set(), set())),
    )
    monkeypatch.setattr(
        "framework.services.runtime_resource_catalog.runtime_resource_catalog",
        AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.runtime_resource_catalog",
        AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[])),
    )
    resolve_model = AsyncMock(
        return_value=SimpleNamespace(model="anthropic/claude-sonnet-4-6", policy=SimpleNamespace(mode="platform"))
    )
    monkeypatch.setattr("app.endpoints.agent_lab.resolve_tenant_model", resolve_model)
    update_conversation = AsyncMock(return_value=conversation)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.commit_candidate_change",
        update_conversation,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._session_messages",
        AsyncMock(return_value=([], None)),
    )

    await update_agent_lab_candidate_overrides(
        AgentLabUpdateCandidateOverridesRequest(runtime_overrides=AgentRuntimeOverrides(top_p=0.8)),
        _http_request(),
        "conv_lab",
        "agent-main",
        authenticated_principal_fixture(
            user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
        ),
    )

    resolve_model.assert_awaited_once()
    update_conversation.assert_awaited_once()
    persisted_candidates = update_conversation.call_args.kwargs["metadata"][AGENT_LAB_METADATA_KEY]["candidates"]
    assert persisted_candidates[0]["runtime_overrides"] == {"top_p": 0.8}


async def test_update_candidate_overrides_rejects_candidate_outside_session(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_agent_lab_session",
        AsyncMock(return_value=conversation),
    )
    update_conversation = AsyncMock()
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.update_conversation",
        update_conversation,
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_agent_lab_candidate_overrides(
            AgentLabUpdateCandidateOverridesRequest(runtime_overrides=AgentRuntimeOverrides(model="openai/gpt-5.4")),
            _http_request(),
            "conv_lab",
            "agent-outside",
            authenticated_principal_fixture(
                user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
            ),
        )

    assert exc_info.value.status_code == 404
    update_conversation.assert_not_awaited()


def test_malformed_stored_lab_record_reports_a_conflict():
    now = datetime.now(timezone.utc)
    with pytest.raises(HTTPException, match="malformed Agent Lab metadata") as error:
        _conversation_to_session(
            ConversationData(
                id="conv_bad_metadata",
                owner_user_id="auth0|user",
                title="Agent Lab",
                agent_id="agent-main",
                origin_type=AGENT_LAB_ORIGIN_TYPE,
                metadata={"agent_lab": "bad metadata shape"},
                created_at=now,
                updated_at=now,
                is_active=True,
            ),
            {},
            available_agent_ids=set(),
        )
    assert error.value.status_code == 409


def test_agent_lab_should_auto_title_stops_after_generated_title():
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Compare renewal risk",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(title_mode="auto", candidates=[]),
        created_at=now,
        updated_at=now,
        is_active=True,
    )

    assert _agent_lab_should_auto_title(conversation) is False

    empty_title = conversation.model_copy(update={"title": ""})
    assert _agent_lab_should_auto_title(empty_title) is False


async def test_session_messages_limits_system_event_parts(monkeypatch, lab_attachment):
    captured_kwargs = {}
    now = datetime.now(timezone.utc)

    async def fake_get_conversation_parts(conversation_id, **kwargs):
        captured_kwargs.update(kwargs)
        assert conversation_id == "conv_lab"
        return [
            SimpleNamespace(
                id=f"part_{index}",
                seq=index,
                content="Compare these",
                started_at=now,
                completed_at=None,
                extra_metadata={
                    "agent_lab_event": "message",
                    "message_id": f"msg_{index}",
                    "responses": [],
                    "attachments": [lab_attachment],
                },
            )
            for index in reversed(range(101))
        ]

    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        fake_get_conversation_parts,
    )

    messages, cursor = await _session_messages("conv_lab", [])

    assert messages[0].attachments[0].original_name == "comparison.pptx"
    assert len(messages) == 100
    assert messages[0].id == "msg_1"
    assert messages[-1].id == "msg_100"
    assert cursor == 1
    assert captured_kwargs == {
        "part_type": "system_event",
        "limit": 101,
        "max_seq": None,
        "newest_first": True,
        "extra_metadata_contains": {"agent_lab_event": "message"},
    }


async def test_session_messages_skips_non_dict_metadata(monkeypatch):
    now = datetime.now(timezone.utc)

    async def fake_get_conversation_parts(*args, **kwargs):
        return [
            SimpleNamespace(
                id="part_bad",
                content="ignore me",
                started_at=now,
                completed_at=None,
                extra_metadata=["bad metadata"],
            ),
            SimpleNamespace(
                id="part_good",
                content="Compare these",
                started_at=now,
                completed_at=None,
                extra_metadata={
                    "agent_lab_event": "message",
                    "message_id": "msg_good",
                    "responses": [],
                },
            ),
        ]

    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        fake_get_conversation_parts,
    )

    messages, cursor = await _session_messages("conv_lab", [])

    assert [message.id for message in messages] == ["msg_good"]


async def test_session_messages_preserves_observed_response_without_a_run(monkeypatch):
    observed_part = SimpleNamespace(
        id="labmsg_seeded",
        content="Original prompt",
        started_at=datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc),
        completed_at=None,
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": "labmsg_seeded",
            "responses": [
                {
                    "candidate_id": "agent-main",
                    "message_id": "labmsg_seeded_0",
                    "content": "Original answer",
                    "observed": True,
                },
                {
                    "candidate_id": "agent-research",
                    "message_id": "labmsg_seeded_1",
                },
            ],
        },
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=[observed_part]),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_agent_lab_run_states",
        AsyncMock(return_value={}),
    )

    messages, cursor = await _session_messages(
        "conv_lab",
        _experiment_candidates(("agent-main", "lane-main"), ("agent-research", "lane-research")),
    )

    assert cursor is None
    assert messages[0].prompt == "Original prompt"
    assert messages[0].responses[0].content == "Original answer"
    assert messages[0].responses[0].observed is True
    assert messages[0].responses[0].status == "completed"
    assert messages[0].responses[1].content == ""
    assert messages[0].responses[1].observed is False
    assert messages[0].responses[1].status == "idle"


@pytest.mark.parametrize("with_attachment", [False, True])
async def test_load_agent_lab_seed_uses_the_root_prompt_that_triggered_the_response(
    monkeypatch, lab_attachment, with_attachment
):
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_database",
        AsyncMock(
            return_value=SimpleNamespace(get_agent=AsyncMock(return_value=AgentConfig(id="agent-main", name="Main")))
        ),
    )
    now = datetime.now(timezone.utc)
    source_conversation = ConversationData(
        id="source-conversation",
        origin_type="user_chat",
        owner_user_id="auth0|user",
        title="Source",
        agent_id="agent-main",
        created_at=now,
        updated_at=now,
    )
    user_part = ConversationPartData(
        id="user-part",
        conversation_id=source_conversation.id,
        part_type="user",
        seq=7,
        content="Original prompt",
    )
    assistant_part = ConversationPartData(
        id="assistant-part",
        conversation_id=source_conversation.id,
        part_type=AGENT_TEXT_PART_TYPE,
        seq=8,
        content="Original answer",
        status="completed",
    )
    require_admin = AsyncMock()
    require_access = AsyncMock(side_effect=HTTPException(status_code=404, detail="Not personally shared"))
    monkeypatch.setattr("app.endpoints.agent_lab.require_tenant_admin_principal", require_admin)
    monkeypatch.setattr("app.endpoints.agent_lab.require_conversation_access", require_access)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation",
        AsyncMock(return_value=source_conversation),
    )
    get_conversation_part = AsyncMock(side_effect=[assistant_part, user_part])
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_part",
        get_conversation_part,
    )
    get_latest_user_part = AsyncMock(return_value=user_part)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_latest_root_user_part_before_seq",
        get_latest_user_part,
    )

    if with_attachment:
        user_part.enrichment_data = {"attachments": [{"file_id": lab_attachment["file_id"]}]}
    authorize = AsyncMock(return_value={lab_attachment["file_id"]: lab_attachment} if with_attachment else {})
    monkeypatch.setattr("app.endpoints.agent_lab.gather_authorized_attachment_metadata_by_file_id", authorize)
    audit = AsyncMock()
    monkeypatch.setattr("app.endpoints.agent_lab.record_audit_event", audit)
    seed = await _load_agent_lab_seed(
        AgentLabSeedRequest(
            source_conversation_id=source_conversation.id,
            source_assistant_part_id=assistant_part.id,
            source_user_part_id=user_part.id,
            source_agent_id="agent-main",
        ),
        authenticated_principal_fixture(
            user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
        ),
    )

    assert [file.file_id for file in seed.attachments] == ([lab_attachment["file_id"]] if with_attachment else [])
    authorize.assert_awaited_once()
    assert seed.prompt == user_part.content
    assert seed.response == assistant_part.content
    assert seed.source_agent_id == "agent-main"
    assert all(
        call.kwargs["conversation_id"] == source_conversation.id for call in get_conversation_part.await_args_list
    )
    get_latest_user_part.assert_awaited_once_with(source_conversation.id, assistant_part.seq)
    require_admin.assert_awaited_once()
    require_access.assert_not_awaited()
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "agent_lab.seed"
    assert audit.await_args.kwargs["resource_id"] == source_conversation.id
    assert audit.await_args.kwargs["after"]["source_owner_user_id"] == "auth0|user"
    assert len(audit.await_args.kwargs["after"]["source_response_sha256"]) == 64
    assert user_part.content not in str(audit.await_args)
    assert assistant_part.content not in str(audit.await_args)

    oversized_user_part = user_part.model_copy(update={"content": "x" * (_PROMPT_MAX_CHARS + 1)})
    get_conversation_part.side_effect = [assistant_part, oversized_user_part]
    with pytest.raises(HTTPException, match="Source prompt exceeds"):
        await _load_agent_lab_seed(
            AgentLabSeedRequest(
                source_conversation_id=source_conversation.id,
                source_assistant_part_id=assistant_part.id,
                source_user_part_id=oversized_user_part.id,
                source_agent_id="agent-main",
            ),
            SimpleNamespace(user_id="auth0|user"),
        )


async def test_seeded_message_persists_original_lane_as_read_only(monkeypatch):
    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.add_system_event_part",
        add_system_event_part,
    )

    message = await _create_seeded_agent_lab_message(
        session_id="conv_lab",
        candidates=[
            AgentLabExperimentCandidate(
                id="main-route",
                kind="agent",
                agent_id="agent-main",
                name="MainAgent",
                display_name="Main Agent",
                conversation_id="lane-main",
            ),
            AgentLabExperimentCandidate(
                id="research-route",
                kind="sub_agent",
                agent_id="agent-research",
                parent_agent_id="agent-main",
                name="ResearchAgent",
                display_name="Research",
                conversation_id="lane-research",
            ),
        ],
        seed=AgentLabSeed(
            source_conversation_id="source-conv",
            source_assistant_part_id="assistant-part",
            source_user_part_id="user-part",
            source_agent_id="agent-main",
            prompt="Original prompt",
            response="Original answer",
        ),
    )

    persisted_lanes = add_system_event_part.await_args.kwargs["extra_metadata"]["responses"]
    assert persisted_lanes[0]["content"] == "Original answer"
    assert persisted_lanes[0]["observed"] is True
    assert "content" not in persisted_lanes[1]
    assert "observed" not in persisted_lanes[1]
    assert message.responses[0].status == "completed"
    assert message.responses[1].status == "idle"
    assert len(message.id) == len("labmsg_") + 32


@pytest.mark.parametrize(
    ("run_status", "run_error"),
    [
        (
            "failed",
            {
                "error_type": "ProviderBadRequest",
                "error_message": "Agent run failed.",
                "error_category": "configuration",
                "retryable": False,
            },
        ),
        ("cancelled", None),
    ],
)
async def test_get_session_exposes_terminal_lane_run_without_assistant_reply(
    monkeypatch,
    run_status,
    run_error,
):
    now = datetime.now(timezone.utc)
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Saved comparison",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            evaluation_source={
                "run_id": "eval-original",
                "attempt_id": "attempt-original",
                "question_id": "question-original",
                "turns": [{"turn_id": "1", "question": "Find the source", "expected_answer": "Use the source"}],
                "eval_environment": None,
                "judge_model_id": "openai/gpt-5.4-mini",
                "judge_reasoning": {"mode": "effort", "effort": "medium"},
                "judge_max_tokens": 4096,
                "runtime_overrides": {},
                "verdict": {"verdict": "fail"},
            },
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                    "conversation_id": "conv_lane_main",
                }
            ],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    message_part = SimpleNamespace(
        id="part_one",
        content="Compare these",
        started_at=now,
        completed_at=None,
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": "labmsg_one",
            "responses": [
                {
                    "candidate_id": "agent-main",
                    "message_id": "labmsg_one_0",
                }
            ],
        },
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_agent_lab_run_states",
        AsyncMock(return_value={("conv_lane_main", "labmsg_one_0"): AgentLabRunState(run_status, run_error)}),
    )
    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=[message_part]),
    )
    schedule_title_generation = AsyncMock()
    monkeypatch.setattr(
        "app.endpoints.agent_lab._schedule_agent_lab_title_generation",
        schedule_title_generation,
    )
    from framework.models.evaluation_lab import EvaluationLabRunReference

    references = [
        EvaluationLabRunReference(run_id="eval-validation", scope="question_set", candidate_ids=["agent-main"])
    ]
    monkeypatch.setattr("app.endpoints.agent_lab._created_agents_for_session", AsyncMock(return_value=[]))
    saved_runs = AsyncMock(return_value=references)
    monkeypatch.setattr(
        "framework.services.evaluation_run_service.EvaluationRunService.list_lab_evaluations", saved_runs
    )

    session = await get_agent_lab_session("conv_lab", SimpleNamespace(user_id="auth0|user"))

    lane = session.messages[0].responses[0]
    assert lane.status == run_status
    assert lane.error_info == run_error
    assert session.evaluation_runs == references
    assert session.evaluation_source.run_id == "eval-original"
    saved_runs.assert_awaited_once_with(session_id="conv_lab")
    schedule_title_generation.assert_not_awaited()


async def test_session_messages_matches_each_exact_run_and_exposes_missing_dispatch(monkeypatch):
    now = datetime.now(timezone.utc)
    parts = [
        SimpleNamespace(
            id=f"part_{message_id}",
            content="Compare these",
            started_at=now,
            completed_at=None,
            extra_metadata={
                "agent_lab_event": "message",
                "message_id": message_id,
                "responses": [
                    {
                        "candidate_id": "agent-main",
                        "message_id": lane_message_id,
                    }
                ],
            },
        )
        for message_id, lane_message_id in [
            ("labmsg_missing", "lane_missing"),
            ("labmsg_queued", "lane_queued"),
            ("labmsg_failed", "lane_failed"),
        ]
    ]
    list_runs = AsyncMock(
        return_value={
            ("conv_lane_main", "lane_failed"): AgentLabRunState(
                "failed", {"error_message": "Provider rejected the request."}
            ),
            ("conv_lane_main", "lane_queued"): AgentLabRunState("queued", None),
        }
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=list(reversed(parts))),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_agent_lab_run_states",
        list_runs,
    )
    receipt = SystemPromptUse(
        scope_key="frozen-root", call_id="root-call", message_id="lane_failed", agent_id="agent-main", provenance=None
    )
    read = AsyncMock(
        return_value={
            "conv_lane_main": [
                receipt,
                receipt.model_copy(update={"message_id": "old-message"}),
                receipt.model_copy(update={"agent_id": "another-agent"}),
            ]
        }
    )
    monkeypatch.setattr("app.endpoints.agent_lab.get_system_prompt_uses", read)

    messages, cursor = await _session_messages(
        "conv_lab",
        _experiment_candidates(("agent-main", "conv_lane_main")),
    )

    assert cursor is None
    assert [message.id for message in messages] == ["labmsg_missing", "labmsg_queued", "labmsg_failed"]
    assert [message.responses[0].status for message in messages] == ["dispatch_pending", "queued", "failed"]
    assert messages[0].responses[0].error_info is None
    assert messages[2].responses[0].error_info == {"error_message": "Provider rejected the request."}
    assert [message.responses[0].system_prompt_provenance for message in messages] == [[], [], [receipt]]
    read.assert_awaited_once_with(["conv_lane_main"], message_ids=["lane_missing", "lane_queued", "lane_failed"])
    list_runs.assert_awaited_once_with(
        {"conv_lane_main": ("lane_missing", "lane_queued", "lane_failed")},
    )


@pytest.mark.usefixtures("message_transaction_boundary")
async def test_create_message_returns_timezone_aware_created_at(monkeypatch, lab_attachment):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                "title_mode": "manual",
                "candidates": [
                    {
                        "id": "agent-main",
                        "kind": "agent",
                        "agent_id": "agent-main",
                        "name": "MainAgent",
                        "display_name": "Main Agent",
                        "conversation_id": "conv_lane_main",
                        "runtime_overrides": {"temperature": 0.2},
                    },
                    {
                        "id": "agent-research",
                        "kind": "sub_agent",
                        "agent_id": "agent-research",
                        "name": "ResearchAgent",
                        "display_name": "Research",
                        "conversation_id": "conv_lane_research",
                    },
                ],
            }
        },
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        assert session_id == "conv_lab"
        assert user_id == "auth0|user"
        assert access_level == "editor"
        return session

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)

    metadata = AsyncMock(return_value={lab_attachment["file_id"]: lab_attachment})
    monkeypatch.setattr("app.endpoints.agent_lab.gather_authorized_attachment_metadata_by_file_id", metadata)
    response = await create_agent_lab_message(
        AgentLabCreateMessageRequest(attachment_ids=[lab_attachment["file_id"]]),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    assert response.message.created_at.endswith("+00:00")
    assert all(lane.status == "dispatch_pending" for lane in response.message.responses)
    persisted_lanes = add_system_event_part.await_args.kwargs["extra_metadata"]["responses"]
    assert persisted_lanes[0]["runtime_overrides"] == {"temperature": 0.2}
    assert add_system_event_part.await_count == 1
    assert response.message.attachments[0].file_id == lab_attachment["file_id"]
    assert (
        add_system_event_part.await_args.kwargs["extra_metadata"]["attachments"][0]["original_name"]
        == "comparison.pptx"
    )
    metadata.assert_awaited_once()


@pytest.mark.usefixtures("message_transaction_boundary")
async def test_create_message_runs_all_configured_lanes(monkeypatch):
    candidates = [
        _mutation_candidate("main"),
        _mutation_candidate("research"),
        _mutation_candidate("records"),
    ]
    lanes = [
        CandidateConversation(
            candidate_id=candidate.id,
            conversation_id=f"lane-{candidate.id}",
        )
        for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=False)
    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab._schedule_agent_lab_title_generation", AsyncMock())

    response = await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Run every configured lane"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    assert [lane.candidate_id for lane in response.message.responses] == ["main", "research", "records"]
    persisted_lanes = add_system_event_part.await_args.kwargs["extra_metadata"]["responses"]
    assert [lane["candidate_id"] for lane in persisted_lanes] == ["main", "research", "records"]


@pytest.mark.usefixtures("message_transaction_boundary")
async def test_create_seeded_message_scope_always_includes_original_lane(monkeypatch):
    candidates = [_mutation_candidate("main"), _mutation_candidate("research"), _mutation_candidate("records")]
    lanes = [
        CandidateConversation(
            candidate_id=candidate.id,
            conversation_id=f"lane-{candidate.id}",
        )
        for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=True)
    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab._schedule_agent_lab_title_generation", AsyncMock())

    response = await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Run every seeded lane"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    assert [lane.candidate_id for lane in response.message.responses] == ["main", "research", "records"]


async def test_create_message_rejects_experiments_over_six_candidates(monkeypatch):
    candidates = [
        _mutation_candidate(candidate_id)
        for candidate_id in ["main", "research", "records", "renewals", "tasks", "email", "meetings"]
    ]
    lanes = [
        CandidateConversation(
            candidate_id=candidate.id,
            conversation_id=f"lane-{candidate.id}",
        )
        for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=False)

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr(
        "app.agent_lab_sessions.available_agent_lab_agent_ids",
        AsyncMock(return_value={candidate.agent_id for candidate in candidates}),
    )

    with pytest.raises(HTTPException, match="cannot run more than 6 candidates") as exc_info:
        await create_agent_lab_message(
            AgentLabCreateMessageRequest(message="Do not run an over-cap session"),
            "conv_lab",
            SimpleNamespace(user_id="auth0|user"),
        )

    assert exc_info.value.status_code == 409


@pytest.mark.usefixtures("message_transaction_boundary")
async def test_create_message_schedules_title_generation_for_default_session(monkeypatch):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                "candidates": [
                    {
                        "id": "agent-main",
                        "kind": "agent",
                        "agent_id": "agent-main",
                        "name": "MainAgent",
                        "display_name": "Main Agent",
                        "conversation_id": "conv_lane_main",
                    },
                    {
                        "id": "agent-research",
                        "kind": "sub_agent",
                        "agent_id": "agent-research",
                        "name": "ResearchAgent",
                        "display_name": "Research",
                        "conversation_id": "conv_lane_research",
                    },
                ],
            }
        },
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    generated_titles = []
    scheduled = []
    warnings = []

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        assert session_id == "conv_lab"
        assert user_id == "auth0|user"
        assert access_level == "editor"
        return session

    async def fake_generate_title_background(conversation_id, seed_message, *, budget_context):
        _ = budget_context
        generated_titles.append((conversation_id, seed_message))

    def fake_fire_and_forget(coro, *, description, on_error=None):
        scheduled.append((coro, description, on_error))
        return SimpleNamespace()

    def warning(message, **kwargs):
        warnings.append((message, kwargs))

    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))
    reset_title = AsyncMock(return_value=True)

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab.conversation_title_store.reset_auto_title", reset_title)
    monkeypatch.setattr("app.endpoints.agent_lab.generate_title_background", fake_generate_title_background)
    monkeypatch.setattr("app.endpoints.agent_lab.fire_and_forget", fake_fire_and_forget)
    monkeypatch.setattr("framework.services.conversation_title_generation.logger.warning", warning)

    await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Compare renewal risk for Acme"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    reset_title.assert_awaited_once_with("conv_lab")
    assert len(scheduled) == 1
    coro, description, on_error = scheduled[0]
    assert description == "generate conversation title"
    assert on_error is not None
    captured_exc = RuntimeError("title failed")
    on_error(captured_exc)
    assert warnings == [
        (
            "Conversation title generation failed",
            {
                "exc_info": (RuntimeError, captured_exc, captured_exc.__traceback__),
                "event": "conversation_title_generation_failed",
                "data": {
                    "conversation_id": "conv_lab",
                    "surface": "agent_lab",
                    "user_id": "auth0|user",
                },
            },
        )
    ]
    await coro
    assert generated_titles == [("conv_lab", "Compare renewal risk for Acme")]


@pytest.mark.usefixtures("message_transaction_boundary")
async def test_create_message_keeps_manual_title(monkeypatch):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Renewal comparison",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                "title_mode": "manual",
                "candidates": [
                    {
                        "id": "agent-main",
                        "kind": "agent",
                        "agent_id": "agent-main",
                        "name": "MainAgent",
                        "display_name": "Main Agent",
                        "conversation_id": "conv_lane_main",
                    },
                    {
                        "id": "agent-research",
                        "kind": "sub_agent",
                        "agent_id": "agent-research",
                        "name": "ResearchAgent",
                        "display_name": "Research",
                        "conversation_id": "conv_lane_research",
                    },
                ],
            }
        },
        created_at=now,
        updated_at=now,
        is_active=True,
    )

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        return session

    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))
    update_conversation = AsyncMock(return_value=None)
    fire_and_forget = Mock()

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", update_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.fire_and_forget", fire_and_forget)

    await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Compare renewal risk for Acme"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    update_conversation.assert_not_awaited()
    fire_and_forget.assert_not_called()


async def test_create_message_rejects_invalid_lane_count_before_persisting(monkeypatch):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                "candidates": [],
                "responses": [],
            }
        },
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    add_system_event_part = AsyncMock(return_value=SimpleNamespace(started_at=datetime(2026, 1, 1)))

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        return session

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)

    with pytest.raises(HTTPException) as exc_info:
        await create_agent_lab_message(
            AgentLabCreateMessageRequest(message="Compare these"),
            "conv_lab",
            SimpleNamespace(user_id="auth0|user"),
        )

    assert exc_info.value.status_code == 400
    add_system_event_part.assert_not_awaited()


async def test_require_agent_lab_session_distinguishes_missing_conversation(monkeypatch):
    require_access = AsyncMock()
    get_conversation = AsyncMock(return_value=None)

    monkeypatch.setattr("app.endpoints.agent_lab.require_conversation_access", require_access)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", get_conversation)

    with pytest.raises(HTTPException) as exc_info:
        await _require_agent_lab_session("conv_missing", "auth0|user")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Agent Lab session 'conv_missing' not found"


async def test_require_agent_lab_session_rejects_non_agent_lab_origin(monkeypatch):
    require_access = AsyncMock()
    get_conversation = AsyncMock(
        return_value=ConversationData(
            id="conv_chat",
            owner_user_id="auth0|user",
            title="Regular Chat",
            origin_type="user_chat",
            metadata={},
            is_active=True,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
    )

    monkeypatch.setattr("app.endpoints.agent_lab.require_conversation_access", require_access)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", get_conversation)

    with pytest.raises(HTTPException) as exc_info:
        await _require_agent_lab_session("conv_chat", "auth0|user")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Conversation 'conv_chat' is not an Agent Lab session"


async def test_require_agent_lab_session_rejects_agent_lab_child_metadata(monkeypatch):
    require_access = AsyncMock()
    get_conversation = AsyncMock(
        return_value=ConversationData(
            id="conv_lane",
            owner_user_id="auth0|user",
            title="Agent Lab - Research",
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata={
                AGENT_LAB_METADATA_KEY: {
                    AGENT_LAB_EXPERIMENT_ID_KEY: "conv_lab",
                    AGENT_LAB_CANDIDATE_ID_KEY: "agent-research",
                }
            },
            is_active=True,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
    )

    monkeypatch.setattr("app.endpoints.agent_lab.require_conversation_access", require_access)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", get_conversation)

    with pytest.raises(HTTPException) as exc_info:
        await _require_agent_lab_session("conv_lane", "auth0|user")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Conversation 'conv_lane' is not an Agent Lab session"


async def test_candidate_catalog_preserves_runtime_defaults_and_display_overrides(monkeypatch):
    candidate = AgentConfig(
        id="agent-custom",
        name="Customer Agent",
        display_name="Stored label",
        is_system_agent=False,
        retrieval_mode="tool_calls",
    )
    invalid = candidate.model_copy(update={"id": "agent-invalid", "name": "Invalid", "llm_config": {"temperature": 25}})
    monkeypatch.setattr(
        "app.endpoints.agent_lab.load_agent_lab_candidate_data",
        AsyncMock(
            return_value=AgentLabCandidateData(
                [candidate, invalid],
                {},
                {candidate.id: 0, invalid.id: 0},
                {candidate.name: "Tenant display override"},
            )
        ),
    )
    projected, rejected = await _agent_lab_candidates()
    assert projected.display_name == "Tenant display override"
    assert projected.runtime_defaults.retrieval_mode == "tool_calls"

    assert not rejected.is_available and rejected.runtime_defaults is None
    assert rejected.unavailable_reason
    from app.endpoints.agent_lab import _resolve_candidates

    with pytest.raises(HTTPException, match="invalid runtime settings") as conflict:
        await _resolve_candidates([invalid.id])
    assert conflict.value.status_code == 409


@pytest.mark.parametrize("summary_location", [None, "response", "effective"])
@pytest.mark.parametrize("overrides,expected", [({}, "automatic"), ({"retrieval_mode": "tool_calls"}, "tool_calls")])
async def test_promoting_saved_response_preserves_overrides_or_rejects_per_call_settings(
    monkeypatch, overrides, expected, summary_location
):
    from app.endpoints import agent_lab

    source = AgentConfig(
        id="agent-main",
        name="Source",
        retrieval_mode="automatic",
        llm_config={"temperature": 1},
        knowledge_bases=[],
    )
    overrides = {**overrides, "temperature": 0, "response_format": None}
    if summary_location == "response":
        overrides["reasoning_summary"] = "detailed"
    session = ConversationData(
        id="lab-session",
        owner_user_id="auth0|user",
        created_at=datetime(2026, 10, 23, tzinfo=timezone.utc),
        updated_at=datetime(2026, 10, 23, tzinfo=timezone.utc),
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            candidates=[
                {
                    "id": "agent-main",
                    "agent_id": "agent-main",
                    "kind": "agent",
                    "name": "Source",
                    "display_name": "Source",
                }
            ],
        ),
    )
    part = SimpleNamespace(
        extra_metadata={
            "responses": [
                {
                    "candidate_id": "agent-main",
                    "message_id": "candidate-message",
                    "runtime_overrides": overrides,
                }
            ]
        }
    )
    if summary_location == "effective":
        effective = AgentLabEffectiveConfig(runtime_overrides={"reasoning_summary": "detailed"})
        part.extra_metadata["responses"][0]["effective_config"] = effective.model_dump(mode="json")
        monkeypatch.setattr(agent_lab, "_resolve_agent_lab_effective_config", AsyncMock(return_value=effective))
    db = SimpleNamespace(
        get_agent=AsyncMock(return_value=source),
        get_skills=AsyncMock(return_value=[]),
        get_artifacts=AsyncMock(return_value=[]),
        get_knowledge_bases=AsyncMock(return_value=[]),
        list_agent_guardrail_instances=AsyncMock(return_value=[]),
    )
    create = AsyncMock(return_value=AgentConfig(id="promoted", name="Promoted", description="Tested agent"))
    monkeypatch.setattr(agent_lab, "_require_agent_lab_session", AsyncMock(return_value=session))
    monkeypatch.setattr(agent_lab, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation_part", AsyncMock(return_value=part))
    monkeypatch.setattr(
        agent_lab.ConversationService, "list_runs", AsyncMock(return_value=[SimpleNamespace(status="completed")])
    )
    monkeypatch.setattr(
        agent_lab,
        "get_prompt_config_service",
        AsyncMock(
            return_value=SimpleNamespace(
                get_effective_prompt_config=AsyncMock(return_value={"block_ids": []}),
            )
        ),
    )
    monkeypatch.setattr(agent_lab.AgentConfigurationService, "create_agent", create)
    monkeypatch.setattr(agent_lab, "configuration_fingerprint", AsyncMock(return_value="a" * 64))
    monkeypatch.setattr(
        agent_lab, "get_agent_lab_resource_options", AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[]))
    )
    monkeypatch.setattr(agent_lab, "bind_knowledge_base_scope_authority", AsyncMock())

    operation = agent_lab.promote_agent_lab_response(
        agent_lab.AgentLabPromotionRequest(name="Promoted", description="Tested agent"),
        Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
        session_id="lab-session",
        message_id="lab-message",
        candidate_id="agent-main",
        current_user=authenticated_principal_fixture(
            user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
        ),
    )

    if summary_location is not None:
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.status_code == 409
        assert (
            failure.value.detail == "These per-call settings cannot be saved as agent configuration: reasoning_summary"
        )
        create.assert_not_awaited()
        return
    result = await operation
    assert result.agent_id == "promoted"
    assert create.await_args.kwargs["retrieval_mode"] == expected
    assert create.await_args.kwargs["llm_config"] == {"temperature": 0}
    assert create.await_args.kwargs["clone_source_agent_id"] == source.id
    assert create.await_args.kwargs["clone_source_config_fingerprint"] == "a" * 64
    assert create.await_args.kwargs["parent_ids"] == []
    assert create.await_args.kwargs["kb_ids"] == []
    db.get_knowledge_bases.assert_not_awaited()


def _stub_agent_lab_override_validation(monkeypatch, model: str) -> AsyncMock:
    from framework.services.runtime_resource_catalog import RuntimeResourceCatalog

    monkeypatch.setattr("app.endpoints.agent_lab.get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_agent_lab_available_resource_ids",
        AsyncMock(return_value=(set(), set())),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.ToolService.list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "framework.services.runtime_resource_catalog.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    resolve_model = AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform")))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.resolve_tenant_model",
        resolve_model,
    )
    return resolve_model


async def test_update_candidate_overrides_validates_reasoning_and_preserves_typed_error(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=SimpleNamespace(llm_config={"model": "xai/grok-4-1-fast-non-reasoning"}))
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_agent_lab_session",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr("app.agent_lab_sessions.require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr("app.endpoints.agent_lab.get_database", AsyncMock(return_value=database))
    _stub_agent_lab_override_validation(monkeypatch, "xai/grok-4-1-fast-non-reasoning")
    update_conversation = AsyncMock(return_value=conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", update_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab._session_messages", AsyncMock(return_value=([], None)))

    with pytest.raises(ReasoningNotSupportedError, match="cannot prove support for explicit reasoning controls"):
        await update_agent_lab_candidate_overrides(
            AgentLabUpdateCandidateOverridesRequest(
                runtime_overrides=AgentRuntimeOverrides(
                    reasoning=ReasoningConfig(mode="effort", effort="low"),
                )
            ),
            _http_request(),
            "conv_lab",
            "agent-main",
            authenticated_principal_fixture(
                user_id="auth0|user", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
            ),
        )

    update_conversation.assert_not_awaited()


@pytest.fixture
def lab_attachment():
    return {
        "file_id": "94ac076b-2cf1-4774-9f81-fabbdce424ef",
        "original_name": "comparison.pptx",
        "file_type": ".pptx",
        "file_size": 1200,
        "content_type": None,
    }


async def test_lab_attachment_authorization_precedes_prompt_persistence(monkeypatch, lab_attachment):
    principal = SimpleNamespace(user_id="test-user")
    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr("app.agent_lab_sessions.require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(
        "app.agent_lab_sessions.stored_candidates", lambda _: [SimpleNamespace(id="lane", runtime_overrides=None)]
    )
    authorize = AsyncMock(side_effect=HTTPException(status_code=404, detail="Attachment not found"))
    persist = AsyncMock()
    monkeypatch.setattr("app.endpoints.agent_lab.gather_authorized_attachment_metadata_by_file_id", authorize)
    monkeypatch.setattr("app.endpoints.agent_lab._persist_current_agent_lab_message", persist)
    with pytest.raises(HTTPException) as error:
        await create_agent_lab_message(
            AgentLabCreateMessageRequest(message="Inspect", attachment_ids=[lab_attachment["file_id"]]),
            "lab",
            principal,
        )
    assert error.value.status_code == 404
    authorize.assert_awaited_once_with([lab_attachment["file_id"]], principal)
    persist.assert_not_awaited()


@pytest.mark.parametrize("attachment_ids", [["bad-id"], ["94ac076b-2cf1-4774-9f81-fabbdce424ef"] * 2])
def test_lab_rejects_invalid_attachment_sets(attachment_ids):
    with pytest.raises(ValueError):
        AgentLabCreateMessageRequest(message="Inspect", attachment_ids=attachment_ids)


@pytest.mark.parametrize("action", ["promote", "approve", "add", "replace", "remove", "overrides"])
async def test_non_admin_editor_cannot_author_lab_agents_or_configurations(monkeypatch, action):
    import app.endpoints.agent_lab as lab

    principal = authenticated_principal_fixture(user_id="editor", tenant_name="tenant-a")
    monkeypatch.setattr(lab, "get_execution_principal", AsyncMock(return_value=principal))
    monkeypatch.setattr(lab, "bind_knowledge_base_scope_authority", AsyncMock())
    read_session = AsyncMock(side_effect=AssertionError("Denied authors must not read or mutate session state"))
    monkeypatch.setattr(lab, "_require_agent_lab_session", read_session)
    monkeypatch.setattr(lab, "_require_configurable_agent_lab_session", read_session)
    request = _http_request()
    operation = {
        "promote": lambda: lab.promote_agent_lab_response(
            lab.AgentLabPromotionRequest(name="Promoted"), request, "session", "message", "candidate", principal
        ),
        "approve": lambda: lab.approve_agent_lab_recommendation(request, "session", "proposal", principal),
        "add": lambda: lab.add_agent_lab_candidate(
            lab.AgentLabCandidateMutationRequest(candidate_id="agent"), "session", principal
        ),
        "replace": lambda: lab.replace_agent_lab_candidate(
            lab.AgentLabCandidateMutationRequest(candidate_id="agent"), "session", "candidate", principal
        ),
        "remove": lambda: lab.remove_agent_lab_candidate("session", "candidate", principal),
        "overrides": lambda: lab.update_agent_lab_candidate_overrides(
            lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides=None),
            request,
            "session",
            "candidate",
            principal,
        ),
    }[action]
    with pytest.raises(HTTPException) as error:
        await operation()
    assert error.value.status_code == 403
    assert error.value.detail.startswith("Tenant admin permission required")
    read_session.assert_not_awaited()


async def test_promotion_refuses_to_drop_unassignable_knowledge_bases(monkeypatch):
    import app.endpoints.agent_lab as lab

    source = AgentConfig(id="source", name="Source", knowledge_bases=["restricted-kb"])
    db = SimpleNamespace(get_agent=AsyncMock(return_value=source))
    monkeypatch.setattr(lab, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(lab, "get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        lab,
        "get_prompt_config_service",
        AsyncMock(return_value=SimpleNamespace(get_effective_prompt_config=AsyncMock(return_value={"block_ids": []}))),
    )
    monkeypatch.setattr(
        lab, "get_agent_lab_resource_options", AsyncMock(return_value=SimpleNamespace(skills=[], artifacts=[]))
    )
    monkeypatch.setattr(
        lab,
        "runtime_knowledge_base_assignment_authorizer",
        AsyncMock(return_value=AsyncMock(return_value=SimpleNamespace(manageable_ids=frozenset()))),
    )
    create = AsyncMock()
    monkeypatch.setattr(lab.AgentConfigurationService, "create_agent", create)
    with pytest.raises(HTTPException) as error:
        await lab._create_improved_agent(
            source_agent_id="source",
            name="Improved",
            description=None,
            current_user=authenticated_principal_fixture(
                user_id="admin", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
            ),
            effective_config=None,
            runtime_overrides={},
            tested_runtime=None,
            source_config_fingerprint="a" * 64,
            runtime_defaults=None,
            creation_metadata={},
        )
    assert error.value.status_code == 409
    assert error.value.detail == "Cannot promote with unassignable knowledge bases: restricted-kb"
    create.assert_not_awaited()


@pytest.mark.parametrize("denied", [False, True])
async def test_owner_can_delete_lab_even_when_source_configuration_is_read_only(monkeypatch, denied):
    from app.endpoints import conversations

    principal = authenticated_principal_fixture(user_id="owner", tenant_name="tenant-a")
    access = AsyncMock(side_effect=HTTPException(403, "Owner access required") if denied else None)
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(conversations, "require_conversation_access", access)
    monkeypatch.setattr(conversations.ConversationService, "delete_conversation", delete)
    monkeypatch.setattr(
        conversations,
        "_require_conversation_mutation_access",
        AsyncMock(side_effect=AssertionError("Configuration immutability must not prevent erasure")),
    )
    if denied:
        with pytest.raises(HTTPException) as error:
            await conversations.delete_conversation("session", principal)
        assert error.value.status_code == 403
        delete.assert_not_awaited()
    else:
        assert await conversations.delete_conversation("session", principal) is None
        delete.assert_awaited_once_with("session")
    access.assert_awaited_once_with("session", principal.user_id, required_access_level="owner")


@pytest.mark.parametrize("case", ["read_only", "not_owner", "not_lab", "disappeared"])
async def test_lab_delete_requires_owner_and_lab_identity_but_not_execution_policy(monkeypatch, case):
    from app.endpoints import agent_lab

    principal = authenticated_principal_fixture(user_id="owner", tenant_name="tenant-a")
    access = AsyncMock(side_effect=HTTPException(403, "Owner access required") if case == "not_owner" else None)
    monkeypatch.setattr(agent_lab, "require_conversation_access", access)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(agent_lab, "is_agent_lab_session_conversation", lambda _: case != "not_lab")
    delete = AsyncMock(return_value=case != "disappeared")
    monkeypatch.setattr(agent_lab.ConversationService, "delete_conversation", delete)
    monkeypatch.setattr(
        agent_lab_sessions,
        "require_writable_agent_lab_session",
        AsyncMock(side_effect=AssertionError("Execution policy must not prevent owner erasure")),
    )
    if case == "read_only":
        assert await agent_lab.delete_agent_lab_session("session", principal) is None
        delete.assert_awaited_once_with("session")
    else:
        with pytest.raises(HTTPException) as error:
            await agent_lab.delete_agent_lab_session("session", principal)
        assert error.value.status_code == (403 if case == "not_owner" else 404)
        if case != "disappeared":
            delete.assert_not_awaited()
    access.assert_awaited_once_with("session", principal.user_id, required_access_level="owner")
