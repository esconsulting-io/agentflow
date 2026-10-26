from datetime import datetime, timezone
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException, Request, status
from pydantic import ValidationError
import pytest

from app.endpoints.agent_lab import (
    _PROMPT_MAX_CHARS,
    AgentLabCandidate,
    AgentLabCandidateMutationRequest,
    AgentLabCreateMessageRequest,
    AgentLabCreateSessionRequest,
    AgentLabLane,
    AgentLabMessage,
    AgentLabMessageLane,
    AgentLabPromotionRequest,
    AgentLabSeed,
    AgentLabSeedRequest,
    AgentLabUpdateCandidateOverridesRequest,
    AgentLabUpdateMessageLaneRequest,
    _agent_lab_candidates,
    _agent_lab_should_auto_title,
    _agent_lab_tool_definition,
    _cleanup_agent_lab_conversations,
    _conversation_to_session,
    _create_seeded_agent_lab_message,
    _iso,
    _load_agent_lab_seed,
    _proposal_with_effective_config,
    _require_agent_lab_session,
    _require_configurable_agent_lab_session,
    _require_writable_agent_lab_session,
    _resolve_candidates,
    _session_messages,
    _stored_candidates,
    add_agent_lab_candidate,
    create_agent_lab_message,
    create_agent_lab_session,
    get_agent_lab_recommendation_state,
    get_agent_lab_session,
    list_agent_lab_candidates,
    list_agent_lab_sessions,
    promote_agent_lab_lane,
    remove_agent_lab_candidate,
    replace_agent_lab_candidate,
    update_agent_lab_candidate_overrides,
    update_agent_lab_message_lane,
)
from app.endpoints.shared import AgentRuntimeOverrides
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ORIGIN_TYPES,
    ConversationData,
    ConversationPartData,
    ConversationRunData,
)
from framework.database.migration_models import Conversation
from framework.models.agent_lab_recommendations import AgentLabEffectiveConfig, AgentLabProposal
from framework.models.agent_models import AgentConfig
from framework.models.memory_policy import MemoryPolicy
from framework.services.agent_lab_conversations import (
    AGENT_LAB_CHILD_RECORD_TYPE,
    AGENT_LAB_METADATA_KEY,
    AGENT_LAB_RECORD_TYPE_KEY,
    AGENT_LAB_SESSION_RECORD_TYPE,
    is_agent_lab_child_conversation,
    is_agent_lab_session_conversation,
)
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments
from framework.services.knowledge_base_assignments import KnowledgeBaseAssignmentAuthorization

agent_lab_origin_migration = importlib.import_module("migrations.versions.0104_agent_lab_origin_types")


def _assignment_snapshots(**counts: int) -> dict[str, ActiveAgentToolAssignments]:
    return {
        agent_id: ActiveAgentToolAssignments(
            agent_id=agent_id,
            agent_name=agent_id,
            tool_fingerprints=tuple((f"tool-{index}", "") for index in range(count)),
        )
        for agent_id, count in counts.items()
    }


@pytest.fixture(autouse=True)
def _canonical_assignment_reader(monkeypatch):
    async def fake_get_database():
        return SimpleNamespace()

    async def fake_get_active_agent_tool_assignments(_db, agent_ids=None):
        return _assignment_snapshots(**dict.fromkeys(agent_ids or [], 0))

    monkeypatch.setattr("app.endpoints.agent_lab.get_database", fake_get_database)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_active_agent_tool_assignments",
        fake_get_active_agent_tool_assignments,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_first_conversation_part_contents",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._available_agent_lab_agent_ids",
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


def _agent_lab_metadata(record_type: str, **payload):
    return {AGENT_LAB_METADATA_KEY: {AGENT_LAB_RECORD_TYPE_KEY: record_type, **payload}}


@pytest.mark.asyncio
async def test_agent_lab_promotion_passes_request_scope_assignment_authorizer(monkeypatch) -> None:
    conversation = _legacy_session_conversation()
    part = SimpleNamespace(
        extra_metadata={
            "lanes": [
                {
                    "target_id": "agent-main",
                    "conversation_id": "lane-1",
                    "message_id": "lane-message-1",
                    "observed": False,
                }
            ]
        }
    )
    source_agent = SimpleNamespace(
        name="MainAgent",
        llm_config={},
        enable_reflection=False,
        memory_policy=MemoryPolicy(),
        retrieval_mode="automatic",
        knowledge_bases=["foreign-kb"],
        max_reflection_attempts=1,
        reflection_model=None,
        reflection_criteria=None,
    )
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=source_agent),
        get_skills=AsyncMock(return_value=[]),
        get_artifacts=AsyncMock(return_value=[]),
        get_guardrails=AsyncMock(return_value=[]),
    )
    created = SimpleNamespace(id="created-agent", name="Promoted", description="Scoped")
    create_sub_agent = AsyncMock(return_value=created)
    authorizer = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({"foreign-kb"}),
            manageable_ids=frozenset(),
        )
    )
    binder = AsyncMock()
    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr("app.endpoints.agent_lab._require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_part",
        AsyncMock(return_value=part),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_runs",
        AsyncMock(return_value=[SimpleNamespace(status="completed")]),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_prompt_config_service",
        AsyncMock(return_value=SimpleNamespace(get_effective_prompt_config=AsyncMock(return_value={"block_ids": []}))),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.SubAgentService.create_sub_agent", create_sub_agent)
    monkeypatch.setattr("app.endpoints.agent_lab.bind_knowledge_base_scope_authority", binder)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.runtime_knowledge_base_assignment_authorizer",
        AsyncMock(return_value=authorizer),
    )
    current_user = SimpleNamespace(user_id="user-1", tenant_name="tenant-1")

    result = await promote_agent_lab_lane(
        AgentLabPromotionRequest(name="Promoted", description="Scoped"),
        Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
        session_id=conversation.id,
        message_id="message-1",
        candidate_id="agent-main",
        current_user=current_user,
    )

    assert result.agent_id == "created-agent"
    binder.assert_awaited_once()
    assert binder.await_args.args[1] is current_user
    authorizer.assert_awaited_once_with(["foreign-kb"], None)
    assert create_sub_agent.await_args.kwargs["kb_ids"] == []
    assert create_sub_agent.await_args.kwargs["authorize_kb_assignment"] is authorizer


@pytest.mark.asyncio
async def test_agent_lab_promotion_maps_assignment_validation_to_non_disclosing_422(monkeypatch) -> None:
    conversation = _legacy_session_conversation()
    part = SimpleNamespace(
        extra_metadata={
            "lanes": [
                {
                    "target_id": "agent-main",
                    "conversation_id": "lane-1",
                    "message_id": "lane-message-1",
                    "observed": False,
                }
            ]
        }
    )
    source_agent = SimpleNamespace(
        name="MainAgent",
        llm_config={},
        enable_reflection=False,
        memory_policy=MemoryPolicy(),
        retrieval_mode="automatic",
        knowledge_bases=["manageable-kb"],
        max_reflection_attempts=1,
        reflection_model=None,
        reflection_criteria=None,
    )
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=source_agent),
        get_skills=AsyncMock(return_value=[]),
        get_artifacts=AsyncMock(return_value=[]),
        get_guardrails=AsyncMock(return_value=[]),
    )
    authorizer = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({"manageable-kb"}),
            manageable_ids=frozenset({"manageable-kb"}),
        )
    )
    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr("app.endpoints.agent_lab._require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_part",
        AsyncMock(return_value=part),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_runs",
        AsyncMock(return_value=[SimpleNamespace(status="completed")]),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_prompt_config_service",
        AsyncMock(return_value=SimpleNamespace(get_effective_prompt_config=AsyncMock(return_value={"block_ids": []}))),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.SubAgentService.create_sub_agent",
        AsyncMock(side_effect=ValueError("foreign-kb")),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.bind_knowledge_base_scope_authority", AsyncMock())
    monkeypatch.setattr(
        "app.endpoints.agent_lab.runtime_knowledge_base_assignment_authorizer",
        AsyncMock(return_value=authorizer),
    )

    with pytest.raises(HTTPException) as exc_info:
        await promote_agent_lab_lane(
            AgentLabPromotionRequest(name="Promoted", description="Scoped"),
            Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            session_id=conversation.id,
            message_id="message-1",
            candidate_id="agent-main",
            current_user=SimpleNamespace(user_id="user-1", tenant_name="tenant-1"),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "The promoted agent contains unavailable configuration"
    assert "foreign-kb" not in exc_info.value.detail


def _legacy_session_conversation(*, auto: dict[str, object] | None = None) -> ConversationData:
    payload = _agent_lab_metadata(
        AGENT_LAB_SESSION_RECORD_TYPE,
        targets=[
            {
                "id": "agent-main",
                "kind": "agent",
                "agent_id": "agent-main",
                "name": "MainAgent",
                "display_name": "Main Agent",
                "description": "",
            }
        ],
        lanes=[{"target_id": "agent-main", "conversation_id": "conv_legacy_lane_main"}],
    )
    if auto is not None:
        payload[AGENT_LAB_METADATA_KEY]["auto"] = auto
    now = datetime.now(timezone.utc)
    return ConversationData(
        id="conv_legacy_lab",
        owner_user_id="auth0|user",
        title="Legacy Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=payload,
        created_at=now,
        updated_at=now,
        is_active=True,
    )


def _legacy_auto_payload() -> dict[str, object]:
    return {
        "mode": "auto",
        "proposals": [
            {
                "proposal": {
                    "id": "proposal-1",
                    "title": "Use a lower temperature",
                    "hypothesis": "A lower temperature may improve consistency.",
                    "changes": [
                        {
                            "path": "temperature",
                            "operation": "replace",
                            "value": 0.2,
                            "rationale": "Reduce sampling variance.",
                        }
                    ],
                    "effective_config": {"runtime_overrides": {"temperature": 0.2}},
                    "expected_tradeoffs": "Responses may be less varied.",
                },
                "status": "recommended",
                "revision": 0,
                "approved_target_id": "agent-main",
            }
        ],
    }


def _is_agent_lab_child_metadata(metadata: dict[str, object]) -> bool:
    payload = metadata.get(AGENT_LAB_METADATA_KEY)
    return isinstance(payload, dict) and payload.get(AGENT_LAB_RECORD_TYPE_KEY) == AGENT_LAB_CHILD_RECORD_TYPE


def test_agent_lab_tool_evidence_uses_registered_definition_for_system_tools(monkeypatch):
    registered = SimpleNamespace(get_tool_definition=lambda: {"type": "function", "function": {"name": "search"}})
    with monkeypatch.context() as patch:
        patch.setattr("app.endpoints.agent_lab.tool_registry.get_tool", lambda _name: registered)
        patch.setattr(
            "app.endpoints.agent_lab.tool_runtime_from_data",
            lambda _tool: pytest.fail("system tool rows must not be rehydrated as executable tools"),
        )

        tool = SimpleNamespace(name="search", source="system", function_code=None)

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


def test_agent_lab_origin_type_is_registered():
    assert AGENT_LAB_ORIGIN_TYPE in CONVERSATION_ORIGIN_TYPES


def test_agent_lab_origin_type_is_in_migration_model_constraint():
    constraint = next(
        item for item in Conversation.__table_args__ if getattr(item, "name", None) == "check_conversation_origin_type"
    )

    constraint_sql = str(constraint.sqltext)
    assert "'agent_lab'" in constraint_sql


def test_agent_lab_session_and_lane_classification_are_mutually_exclusive():
    conversation = ConversationData(
        id="conv_ambiguous",
        owner_user_id="auth0|user",
        title="Ambiguous Agent Lab row",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata("unknown", candidates=[], lanes=[], session_id="conv_parent"),
        is_active=True,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_child_conversation(conversation) is False


def test_agent_lab_classification_treats_conversation_fakes_without_origin_as_not_agent_lab():
    conversation = SimpleNamespace(id="conv_fake")

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_child_conversation(conversation) is False


def test_agent_lab_classification_requires_owned_metadata_key():
    conversation = SimpleNamespace(id="conv_agent_lab_untyped", origin_type=AGENT_LAB_ORIGIN_TYPE, metadata={})

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_child_conversation(conversation) is False


def test_agent_lab_classification_rejects_invalid_owned_metadata():
    session_conversation = SimpleNamespace(
        id="conv_empty_session",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE),
    )
    empty_lane_conversation = SimpleNamespace(
        id="conv_empty_lane",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_CHILD_RECORD_TYPE),
    )
    lane_without_session = SimpleNamespace(
        id="conv_lane_without_session",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_CHILD_RECORD_TYPE, candidate={"id": "MainAgent"}),
    )

    assert is_agent_lab_session_conversation(session_conversation) is False
    assert is_agent_lab_child_conversation(empty_lane_conversation) is False
    assert is_agent_lab_child_conversation(lane_without_session) is False


def test_agent_lab_classification_accepts_pre_candidate_target_sessions():
    conversation = SimpleNamespace(
        id="conv_legacy_lab",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            targets=[{"id": "agent-main"}],
            lanes=[{"target_id": "agent-main", "conversation_id": "lane-main"}],
        ),
    )

    assert is_agent_lab_session_conversation(conversation) is True


def test_agent_lab_classification_accepts_database_extra_metadata_shape():
    conversation = SimpleNamespace(
        id="conv_lane",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=object(),
        extra_metadata=_agent_lab_metadata(AGENT_LAB_CHILD_RECORD_TYPE, session_id="conv_parent"),
    )

    assert is_agent_lab_session_conversation(conversation) is False
    assert is_agent_lab_child_conversation(conversation) is True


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


@pytest.mark.parametrize("candidate_ids", [["a"], ["a", "b"], ["a", "b", "c"]])
def test_create_session_accepts_up_to_three_candidates(candidate_ids):
    assert AgentLabCreateSessionRequest(candidate_ids=candidate_ids).candidate_ids == candidate_ids


def test_create_session_rejects_more_than_three_candidates():
    with pytest.raises(ValidationError, match="more than 3 candidates"):
        AgentLabCreateSessionRequest(candidate_ids=["a", "b", "c", "d"])


def test_create_session_accepts_duplicate_candidates_as_distinct_slots():
    assert AgentLabCreateSessionRequest(candidate_ids=["a", "a"]).candidate_ids == ["a", "a"]


@pytest.mark.asyncio
async def test_resolve_candidates_materializes_duplicate_slots(monkeypatch):
    candidate = AgentLabCandidate(
        id="agent-main",
        kind="agent",
        agent_id="agent-main",
        name="MainAgent",
        display_name="Main Agent",
        tool_count=0,
    )
    monkeypatch.setattr("app.endpoints.agent_lab._agent_lab_candidates", AsyncMock(return_value=[candidate]))

    resolved = await _resolve_candidates(["agent-main", "agent-main", "agent-main"])

    assert [item.id for item in resolved] == [
        "agent-main",
        "agent-main__agent_lab_slot_2",
        "agent-main__agent_lab_slot_3",
    ]
    assert [item.agent_id for item in resolved] == ["agent-main"] * 3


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


def _mutation_conversation(
    candidates: list[AgentLabCandidate],
    lanes: list[AgentLabLane],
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
        AGENT_LAB_SESSION_RECORD_TYPE,
        candidates=[
            candidate.model_dump(exclude={"tool_count", "is_available"}, exclude_none=True) for candidate in candidates
        ],
        lanes=[lane.model_dump() for lane in lanes],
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
            "lanes": lanes,
        },
    )


@pytest.mark.asyncio
async def test_add_candidate_creates_a_new_duplicate_slot_and_seed_lane(monkeypatch):
    main = _mutation_candidate("main")
    research = _mutation_candidate("research")
    lanes = [
        AgentLabLane(candidate_id="main", conversation_id="lane-main"),
        AgentLabLane(candidate_id="research", conversation_id="lane-research"),
    ]
    conversation = _mutation_conversation([main, research], lanes)
    message_part = _seed_message_part(
        [
            {
                "candidate_id": "main",
                "conversation_id": "lane-main",
                "message_id": "labmsg_seed_0",
                "content": "Original answer",
                "observed": True,
            },
            {
                "candidate_id": "research",
                "conversation_id": "lane-research",
                "message_id": "labmsg_seed_1",
            },
        ]
    )
    new_candidate = _mutation_candidate("main", "main")
    child = SimpleNamespace(id="lane-main-2")
    updated_response = object()
    update_calls = []
    replace_seed_calls = []

    async def fake_update(_session_id, *, metadata):
        update_calls.append(metadata)
        return conversation.model_copy(update={"metadata": metadata})

    async def fake_replace(_parts, next_lanes):
        replace_seed_calls.append(next_lanes)

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=[message_part]),
    )
    monkeypatch.setattr("app.endpoints.agent_lab._resolve_candidates", AsyncMock(return_value=[new_candidate]))

    async def fake_create_child(**kwargs):
        return kwargs["candidate"], child

    monkeypatch.setattr("app.endpoints.agent_lab._create_agent_lab_child_conversation", fake_create_child)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update)
    monkeypatch.setattr("app.endpoints.agent_lab._replace_seeded_message_lanes", fake_replace)
    monkeypatch.setattr("app.endpoints.agent_lab._agent_lab_session_response", AsyncMock(return_value=updated_response))

    response = await add_agent_lab_candidate(
        AgentLabCandidateMutationRequest(candidate_id="main"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert response is updated_response
    assert [candidate["id"] for candidate in update_calls[0][AGENT_LAB_METADATA_KEY]["candidates"]] == [
        "main",
        "research",
        "main__agent_lab_slot_2",
    ]
    assert [lane.candidate_id for lane in replace_seed_calls[0]] == [
        "main",
        "research",
        "main__agent_lab_slot_2",
    ]


@pytest.mark.asyncio
async def test_replace_candidate_keeps_slot_identity_and_clears_overrides_for_new_agent(monkeypatch):
    current = _mutation_candidate(
        "comparison-slot",
        "research",
        runtime_overrides={"temperature": 0.7},
    )
    main = _mutation_candidate("main")
    lanes = [
        AgentLabLane(candidate_id="main", conversation_id="lane-main"),
        AgentLabLane(candidate_id="comparison-slot", conversation_id="lane-comparison"),
    ]
    conversation = _mutation_conversation([main, current], lanes)
    message_part = _seed_message_part(
        [
            {"candidate_id": "main", "conversation_id": "lane-main", "message_id": "seed-0", "observed": True},
            {
                "candidate_id": "comparison-slot",
                "conversation_id": "lane-comparison",
                "message_id": "seed-1",
                "runtime_overrides": {"temperature": 0.7},
            },
        ]
    )
    next_candidate = _mutation_candidate("records")
    child = SimpleNamespace(
        id="lane-comparison",
        agent_id="research",
        metadata={"unrelated": True, AGENT_LAB_METADATA_KEY: {"candidate": {"id": "comparison-slot"}}},
    )
    child_updates = []
    parent_updates = []
    seed_updates = []

    async def fake_update(conversation_id, **kwargs):
        if conversation_id == "lane-comparison":
            child_updates.append(kwargs)
            return child
        parent_updates.append(kwargs["metadata"])
        return conversation.model_copy(update={"metadata": kwargs["metadata"]})

    async def fake_replace(_parts, next_lanes):
        seed_updates.append(next_lanes)

    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_configurable_agent_lab_session",
        AsyncMock(return_value=(conversation, conversation.metadata[AGENT_LAB_METADATA_KEY], [message_part])),
    )
    monkeypatch.setattr("app.endpoints.agent_lab._resolve_candidates", AsyncMock(return_value=[next_candidate]))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", AsyncMock(return_value=child))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update)
    monkeypatch.setattr("app.endpoints.agent_lab._replace_seeded_message_lanes", fake_replace)
    monkeypatch.setattr("app.endpoints.agent_lab._agent_lab_session_response", AsyncMock(return_value=object()))

    await replace_agent_lab_candidate(
        AgentLabCandidateMutationRequest(candidate_id="records"),
        "conv_lab",
        "comparison-slot",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert child_updates[0]["agent_id"] == "records"
    assert child_updates[0]["metadata"][AGENT_LAB_METADATA_KEY]["candidate"]["id"] == "comparison-slot"
    replaced_candidate = parent_updates[0][AGENT_LAB_METADATA_KEY]["candidates"][1]
    assert replaced_candidate["id"] == "comparison-slot"
    assert replaced_candidate["agent_id"] == "records"
    assert "runtime_overrides" not in replaced_candidate
    assert seed_updates[0][1].runtime_overrides is None


@pytest.mark.asyncio
async def test_remove_candidate_deletes_only_the_candidate_lane_and_preserves_seed_lane(monkeypatch):
    main = _mutation_candidate("main")
    research = _mutation_candidate("research")
    lanes = [
        AgentLabLane(candidate_id="main", conversation_id="lane-main"),
        AgentLabLane(candidate_id="research", conversation_id="lane-research"),
    ]
    conversation = _mutation_conversation([main, research], lanes)
    message_part = _seed_message_part(
        [
            {"candidate_id": "main", "conversation_id": "lane-main", "message_id": "seed-0", "observed": True},
            {"candidate_id": "research", "conversation_id": "lane-research", "message_id": "seed-1"},
        ]
    )
    parent_updates = []
    seed_updates = []
    deleted = []

    async def fake_update(_session_id, *, metadata):
        parent_updates.append(metadata)
        return conversation.model_copy(update={"metadata": metadata})

    async def fake_replace(_parts, next_lanes):
        seed_updates.append(next_lanes)

    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_configurable_agent_lab_session",
        AsyncMock(return_value=(conversation, conversation.metadata[AGENT_LAB_METADATA_KEY], [message_part])),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.delete_conversation",
        AsyncMock(side_effect=lambda conversation_id: deleted.append(conversation_id) or True),
    )
    monkeypatch.setattr("app.endpoints.agent_lab._replace_seeded_message_lanes", fake_replace)
    monkeypatch.setattr("app.endpoints.agent_lab._agent_lab_session_response", AsyncMock(return_value=object()))

    await remove_agent_lab_candidate(
        "conv_lab",
        "research",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert deleted == ["lane-research"]
    assert [candidate["id"] for candidate in parent_updates[0][AGENT_LAB_METADATA_KEY]["candidates"]] == ["main"]
    assert [lane.candidate_id for lane in seed_updates[0]] == ["main"]


@pytest.mark.asyncio
async def test_candidate_mutations_reject_sent_prompts_and_original_seed_slot(monkeypatch):
    conversation = _mutation_conversation(
        [_mutation_candidate("main"), _mutation_candidate("research")],
        [
            AgentLabLane(candidate_id="main", conversation_id="lane-main"),
            AgentLabLane(candidate_id="research", conversation_id="lane-research"),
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
            AgentLabLane(candidate_id="main", conversation_id="lane-main"),
            AgentLabLane(candidate_id="research", conversation_id="lane-research"),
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
        await remove_agent_lab_candidate("conv_lab", "main", SimpleNamespace(user_id="auth0|user"))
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


def test_agent_lab_runtime_overrides_accept_strict_response_format():
    overrides = AgentRuntimeOverrides(response_format=_strict_response_format())

    assert overrides.response_format == _strict_response_format()


def test_agent_lab_runtime_overrides_reject_non_strict_nested_object():
    response_format = _strict_response_format()
    response_format["json_schema"]["schema"]["properties"]["answer"] = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }

    with pytest.raises(ValidationError, match="additionalProperties"):
        AgentRuntimeOverrides(response_format=response_format)


def test_agent_lab_runtime_overrides_defer_top_p_capability_to_effective_model_resolution():
    overrides = AgentRuntimeOverrides(model="openai/gpt-5.4-mini", top_p=0.8)

    assert overrides.top_p == 0.8


def test_agent_lab_override_update_uses_null_as_the_clear_contract():
    assert AgentLabUpdateCandidateOverridesRequest(runtime_overrides=None).runtime_overrides is None

    with pytest.raises(ValidationError, match="null or include at least one override"):
        AgentLabUpdateCandidateOverridesRequest(runtime_overrides=AgentRuntimeOverrides())


def test_iso_returns_timezone_aware_utc_for_missing_and_naive_values():
    assert _iso(None).endswith("+00:00")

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
                    AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
                    "candidates": [
                        {
                            "id": "agent-main",
                            "kind": "agent",
                            "agent_id": "agent-main",
                            "name": "MainAgent",
                            "display_name": "Main Agent",
                            "description": "",
                        },
                        {
                            "id": "agent-research",
                            "kind": "sub_agent",
                            "agent_id": "agent-research",
                            "parent_agent_id": "agent-main",
                            "name": "ResearchAgent",
                            "display_name": "Research",
                            "description": "",
                        },
                    ],
                    "lanes": [
                        {
                            "candidate_id": "agent-main",
                            "conversation_id": "conv_lane_main",
                        },
                        {
                            "candidate_id": "agent-research",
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
    assert [lane.conversation_id for lane in session.lanes] == ["conv_lane_main", "conv_lane_research"]
    assert [candidate.is_available for candidate in session.candidates] == [True, True]
    assert session.read_only is False


def test_conversation_to_session_reads_legacy_approval_id_as_read_only():
    conversation = _legacy_session_conversation(auto=_legacy_auto_payload())
    payload = conversation.metadata[AGENT_LAB_METADATA_KEY]
    payload["candidates"] = payload.pop("targets")
    payload["lanes"] = [{"candidate_id": lane.pop("target_id"), **lane} for lane in payload["lanes"]]

    session = _conversation_to_session(
        conversation,
        _assignment_snapshots(**{"agent-main": 3}),
        available_agent_ids={"agent-main"},
    )

    assert [candidate.id for candidate in session.candidates] == ["agent-main"]
    assert [lane.candidate_id for lane in session.lanes] == ["agent-main"]
    assert session.auto.proposals[0].approved_candidate_id == "agent-main"
    assert session.read_only is True


@pytest.mark.asyncio
async def test_get_agent_lab_recommendation_state_reads_legacy_approval_id(monkeypatch):
    conversation = _legacy_session_conversation(auto=_legacy_auto_payload())
    monkeypatch.setattr(
        "app.endpoints.agent_lab._require_agent_lab_session",
        AsyncMock(return_value=conversation),
    )

    state = await get_agent_lab_recommendation_state("conv_legacy_lab", SimpleNamespace(user_id="auth0|user"))

    assert state.proposals[0].approved_candidate_id == "agent-main"


@pytest.mark.asyncio
async def test_unavailable_candidate_makes_session_read_only_and_blocks_writes(monkeypatch):
    candidates = [_mutation_candidate("active"), _mutation_candidate("deleted")]
    conversation = _mutation_conversation(
        candidates,
        [
            AgentLabLane(candidate_id="active", conversation_id="lane-active"),
            AgentLabLane(candidate_id="deleted", conversation_id="lane-deleted"),
        ],
        seeded=False,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._available_agent_lab_agent_ids",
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
        await _require_writable_agent_lab_session(conversation)


@pytest.mark.asyncio
async def test_pre_candidate_target_session_is_read_only_for_writes():
    conversation = _legacy_session_conversation()

    with pytest.raises(HTTPException) as exc_info:
        await _require_writable_agent_lab_session(conversation)

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == "Agent Lab session is read-only because it uses the legacy target format"


def test_conversation_to_session_caps_legacy_sessions_without_deleting_data():
    candidates = [_mutation_candidate(candidate_id) for candidate_id in ["main", "research", "records", "renewals"]]
    lanes = [
        AgentLabLane(candidate_id=candidate.id, conversation_id=f"lane-{candidate.id}") for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=False)
    message = AgentLabMessage(
        id="labmsg-legacy",
        prompt="Compare the legacy runs",
        created_at="2026-08-21T00:00:00+00:00",
        lanes=[
            AgentLabMessageLane(
                candidate_id=candidate.id,
                conversation_id=f"lane-{candidate.id}",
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

    assert [candidate.id for candidate in session.candidates] == ["main", "research", "records"]
    assert [lane.candidate_id for lane in session.lanes] == ["main", "research", "records"]
    assert [lane.candidate_id for lane in session.messages[0].lanes] == ["main", "research", "records"]
    assert session.read_only is True
    assert [candidate.id for candidate in _stored_candidates(conversation)] == [
        "main",
        "research",
        "records",
        "renewals",
    ]


@pytest.mark.asyncio
async def test_update_candidate_overrides_persists_response_format_and_preserves_metadata(monkeypatch):
    now = datetime.utcnow()
    metadata = {
        "unrelated": {"preserved": True},
        AGENT_LAB_METADATA_KEY: {
            AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
            "title_mode": "manual",
            "custom": "preserved",
            "candidates": [
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                },
                {
                    "id": "agent-research",
                    "kind": "sub_agent",
                    "agent_id": "agent-research",
                    "parent_agent_id": "agent-main",
                    "name": "ResearchAgent",
                    "display_name": "Research",
                },
            ],
            "lanes": [],
        },
    }
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=metadata,
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    update_conversation = Mock()

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        assert session_id == "conv_lab"
        assert user_id == "auth0|user"
        assert access_level == "editor"
        return conversation

    async def fake_update_conversation(session_id, *, metadata):
        assert session_id == "conv_lab"
        updated = ConversationData(
            id=conversation.id,
            owner_user_id=conversation.owner_user_id,
            title=conversation.title,
            agent_id=conversation.agent_id,
            origin_type=conversation.origin_type,
            metadata=metadata,
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
            is_active=True,
        )
        update_conversation(session_id, metadata=metadata)
        return updated

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.update_conversation",
        fake_update_conversation,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._session_messages",
        AsyncMock(
            return_value=(
                [
                    AgentLabMessage(
                        id="labmsg_1",
                        prompt="Compare this response.",
                        created_at=now.isoformat(),
                        lanes=[],
                    )
                ],
                False,
            )
        ),
    )

    response = await update_agent_lab_candidate_overrides(
        AgentLabUpdateCandidateOverridesRequest(
            runtime_overrides=AgentRuntimeOverrides(
                model="openai/gpt-5.4",
                response_format=_strict_response_format(),
            )
        ),
        "conv_lab",
        "agent-research",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert response.candidates[1].runtime_overrides is not None
    assert response.candidates[1].runtime_overrides.response_format == _strict_response_format()
    assert [message.id for message in response.messages] == ["labmsg_1"]
    persisted_metadata = update_conversation.call_args.kwargs["metadata"]
    assert persisted_metadata["unrelated"] == {"preserved": True}
    assert persisted_metadata[AGENT_LAB_METADATA_KEY]["custom"] == "preserved"
    assert persisted_metadata[AGENT_LAB_METADATA_KEY]["candidates"][0].get("runtime_overrides") is None
    assert persisted_metadata[AGENT_LAB_METADATA_KEY]["candidates"][1]["runtime_overrides"] == {
        "model": "openai/gpt-5.4",
        "response_format": _strict_response_format(),
    }


@pytest.mark.asyncio
async def test_update_candidate_overrides_rejects_top_p_against_candidate_default_model(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
            lanes=[],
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
    update_conversation = AsyncMock()
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.update_conversation",
        update_conversation,
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_agent_lab_candidate_overrides(
            AgentLabUpdateCandidateOverridesRequest(runtime_overrides=AgentRuntimeOverrides(top_p=0.8)),
            "conv_lab",
            "agent-main",
            SimpleNamespace(user_id="auth0|user"),
        )

    assert exc_info.value.status_code == 422
    assert "gpt-5.4-mini" in exc_info.value.detail
    assert "Top P" in exc_info.value.detail
    update_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_candidate_overrides_validates_top_p_against_effective_tenant_model(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
            lanes=[],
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
    resolve_model = AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-sonnet-4-6"))
    monkeypatch.setattr("app.endpoints.agent_lab.resolve_tenant_model", resolve_model)
    update_conversation = AsyncMock(return_value=conversation)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.update_conversation",
        update_conversation,
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab._session_messages",
        AsyncMock(return_value=([], False)),
    )

    await update_agent_lab_candidate_overrides(
        AgentLabUpdateCandidateOverridesRequest(runtime_overrides=AgentRuntimeOverrides(top_p=0.8)),
        "conv_lab",
        "agent-main",
        SimpleNamespace(user_id="auth0|user"),
    )

    resolve_model.assert_awaited_once()
    update_conversation.assert_awaited_once()
    persisted_candidates = update_conversation.call_args.kwargs["metadata"][AGENT_LAB_METADATA_KEY]["candidates"]
    assert persisted_candidates[0]["runtime_overrides"] == {"top_p": 0.8}


@pytest.mark.asyncio
async def test_update_candidate_overrides_rejects_candidate_outside_session(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            candidates=[
                {
                    "id": "agent-main",
                    "kind": "agent",
                    "agent_id": "agent-main",
                    "name": "MainAgent",
                    "display_name": "Main Agent",
                }
            ],
            lanes=[],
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
            "conv_lab",
            "agent-outside",
            SimpleNamespace(user_id="auth0|user"),
        )

    assert exc_info.value.status_code == 404
    update_conversation.assert_not_awaited()


def test_conversation_to_session_logs_invalid_agent_lab_metadata(monkeypatch):
    warning = Mock()
    now = datetime.utcnow()
    monkeypatch.setattr("app.endpoints.agent_lab.logger.warning", warning)

    session = _conversation_to_session(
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

    assert session.candidates == []
    assert session.lanes == []
    warning.assert_called_once_with(
        "Malformed Agent Lab metadata for conversation: conv_bad_metadata",
        event="agent_lab_metadata_invalid",
        data={
            "conversation_id": "conv_bad_metadata",
            "payload_type": "str",
        },
    )


def test_agent_lab_should_auto_title_stops_after_generated_title():
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Compare renewal risk",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE, title_mode="auto", candidates=[], lanes=[]),
        created_at=now,
        updated_at=now,
        is_active=True,
    )

    assert _agent_lab_should_auto_title(conversation) is False

    empty_title = conversation.model_copy(update={"title": ""})
    assert _agent_lab_should_auto_title(empty_title) is False


@pytest.mark.asyncio
async def test_session_messages_limits_system_event_parts(monkeypatch):
    captured_kwargs = {}
    now = datetime.now(timezone.utc)

    async def fake_get_conversation_parts(conversation_id, **kwargs):
        captured_kwargs.update(kwargs)
        assert conversation_id == "conv_lab"
        return [
            SimpleNamespace(
                id=f"part_{index}",
                content="Compare these",
                started_at=now,
                completed_at=None,
                extra_metadata={
                    "agent_lab_event": "message",
                    "message_id": f"msg_{index}",
                    "lanes": [],
                },
            )
            for index in range(101)
        ]

    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        fake_get_conversation_parts,
    )

    messages, has_more = await _session_messages("conv_lab")

    assert len(messages) == 100
    assert messages[0].id == "msg_0"
    assert messages[-1].id == "msg_99"
    assert has_more is True
    assert captured_kwargs == {
        "part_type": "system_event",
        "limit": 101,
        "extra_metadata_contains": {"agent_lab_event": "message"},
    }


@pytest.mark.asyncio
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
                    "lanes": [],
                },
            ),
        ]

    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        fake_get_conversation_parts,
    )

    messages, has_more = await _session_messages("conv_lab")

    assert [message.id for message in messages] == ["msg_good"]


@pytest.mark.asyncio
async def test_session_messages_preserves_observed_response_without_a_run(monkeypatch):
    observed_part = SimpleNamespace(
        id="labmsg_seeded",
        content="Original prompt",
        started_at=datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc),
        completed_at=None,
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": "labmsg_seeded",
            "lanes": [
                {
                    "candidate_id": "agent-main",
                    "conversation_id": "lane-main",
                    "message_id": "labmsg_seeded_0",
                    "content": "Original answer",
                    "observed": True,
                },
                {
                    "candidate_id": "agent-research",
                    "conversation_id": "lane-research",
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
        "app.endpoints.agent_lab.ConversationService.list_runs",
        AsyncMock(return_value=[]),
    )

    messages, has_more = await _session_messages("conv_lab")

    assert has_more is False
    assert messages[0].prompt == "Original prompt"
    assert messages[0].lanes[0].content == "Original answer"
    assert messages[0].lanes[0].observed is True
    assert messages[0].lanes[0].status == "completed"
    assert messages[0].lanes[1].content == ""
    assert messages[0].lanes[1].observed is False
    assert messages[0].lanes[1].status == "idle"


@pytest.mark.asyncio
async def test_session_messages_reads_pre_candidate_target_lanes(monkeypatch):
    part = SimpleNamespace(
        id="labmsg_legacy",
        content="Compare these",
        started_at=datetime.now(timezone.utc),
        completed_at=None,
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": "labmsg_legacy",
            "lanes": [
                {
                    "target_id": "agent-main",
                    "conversation_id": "lane-main",
                    "message_id": "lane-message-main",
                    "observed": True,
                    "content": "Original answer",
                }
            ],
        },
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=[part]),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_runs",
        AsyncMock(return_value=[]),
    )

    messages, has_more = await _session_messages("conv_legacy_lab")

    assert has_more is False
    assert messages[0].lanes[0].candidate_id == "agent-main"
    assert messages[0].lanes[0].content == "Original answer"
    assert messages[0].lanes[0].status == "completed"


@pytest.mark.asyncio
async def test_load_agent_lab_seed_uses_the_root_prompt_that_triggered_the_response(monkeypatch):
    now = datetime.now(timezone.utc)
    source_conversation = ConversationData(
        id="source-conversation",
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

    seed = await _load_agent_lab_seed(
        AgentLabSeedRequest(
            source_conversation_id=source_conversation.id,
            source_assistant_part_id=assistant_part.id,
            source_user_part_id=user_part.id,
            source_agent_id="agent-main",
        ),
        SimpleNamespace(user_id="auth0|user"),
    )

    assert seed.prompt == user_part.content
    assert seed.response == assistant_part.content
    assert seed.source_agent_id == "agent-main"
    assert all(
        call.kwargs["conversation_id"] == source_conversation.id for call in get_conversation_part.await_args_list
    )
    get_latest_user_part.assert_awaited_once_with(source_conversation.id, assistant_part.seq)
    require_admin.assert_awaited_once()
    require_access.assert_not_awaited()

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


@pytest.mark.asyncio
async def test_seeded_message_persists_original_lane_as_read_only(monkeypatch):
    add_system_event_part = AsyncMock()
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.add_system_event_part",
        add_system_event_part,
    )

    message = await _create_seeded_agent_lab_message(
        session_id="conv_lab",
        lanes=[
            AgentLabLane(candidate_id="main-route", conversation_id="lane-main"),
            AgentLabLane(candidate_id="research-route", conversation_id="lane-research"),
        ],
        candidates=[
            AgentLabCandidate(
                id="main-route",
                kind="agent",
                agent_id="agent-main",
                name="MainAgent",
                display_name="Main Agent",
                tool_count=0,
            ),
            AgentLabCandidate(
                id="research-route",
                kind="sub_agent",
                agent_id="agent-research",
                parent_agent_id="agent-main",
                name="ResearchAgent",
                display_name="Research",
                tool_count=0,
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

    persisted_lanes = add_system_event_part.await_args.kwargs["extra_metadata"]["lanes"]
    assert persisted_lanes[0]["content"] == "Original answer"
    assert persisted_lanes[0]["observed"] is True
    assert "content" not in persisted_lanes[1]
    assert "observed" not in persisted_lanes[1]
    assert message.lanes[0].status == "completed"
    assert message.lanes[1].status == "idle"
    assert len(message.id) == len("labmsg_") + 32


@pytest.mark.asyncio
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
        metadata=_agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE, candidates=[], lanes=[]),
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
            "lanes": [
                {
                    "candidate_id": "agent-main",
                    "conversation_id": "conv_lane_main",
                    "message_id": "labmsg_one_0",
                }
            ],
        },
    )
    database = SimpleNamespace(
        list_conversation_runs=AsyncMock(
            return_value=[
                ConversationRunData(
                    id="failed_run",
                    conversation_id="conv_lane_main",
                    message_id="labmsg_one_0",
                    status=run_status,
                    started_at=now,
                    updated_at=now,
                    completed_at=now,
                    error_info=run_error,
                ),
            ]
        )
    )
    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=[message_part]),
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.get_database",
        AsyncMock(return_value=database),
    )
    schedule_title_generation = AsyncMock()
    monkeypatch.setattr(
        "app.endpoints.agent_lab._schedule_agent_lab_title_generation",
        schedule_title_generation,
    )

    session = await get_agent_lab_session("conv_lab", SimpleNamespace(user_id="auth0|user"))

    lane = session.messages[0].lanes[0]
    assert lane.status == run_status
    assert lane.error_info == run_error
    schedule_title_generation.assert_not_awaited()


@pytest.mark.asyncio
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
                "lanes": [
                    {
                        "candidate_id": "agent-main",
                        "conversation_id": "conv_lane_main",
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
        return_value=[
            ConversationRunData(
                id="run_failed",
                conversation_id="conv_lane_main",
                message_id="lane_failed",
                status="failed",
                started_at=now,
                updated_at=now,
                completed_at=now,
                error_info={"error_message": "Provider rejected the request."},
            ),
            ConversationRunData(
                id="run_queued",
                conversation_id="conv_lane_main",
                message_id="lane_queued",
                status="queued",
                started_at=now,
                updated_at=now,
            ),
        ]
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_parts",
        AsyncMock(return_value=parts),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_runs",
        list_runs,
    )

    messages, has_more = await _session_messages("conv_lab")

    assert has_more is False
    assert [message.id for message in messages] == ["labmsg_missing", "labmsg_queued", "labmsg_failed"]
    assert [message.lanes[0].status for message in messages] == ["dispatch_pending", "queued", "failed"]
    assert messages[0].lanes[0].error_info is None
    assert messages[2].lanes[0].error_info == {"error_message": "Provider rejected the request."}
    list_runs.assert_awaited_once_with(
        "conv_lane_main",
        message_ids=("lane_missing", "lane_queued", "lane_failed"),
        limit=3,
    )


@pytest.mark.asyncio
async def test_create_session_cleans_up_created_conversations_when_lane_creation_fails(monkeypatch):
    candidates = [
        AgentLabCandidate(
            id="agent-main",
            kind="agent",
            agent_id="agent-main",
            name="MainAgent",
            display_name="Main Agent",
            tool_count=0,
        ),
        AgentLabCandidate(
            id="agent-research",
            kind="sub_agent",
            agent_id="agent-research",
            parent_agent_id="agent-main",
            name="ResearchAgent",
            display_name="Research",
            tool_count=0,
        ),
        AgentLabCandidate(
            id="agent-renewals",
            kind="sub_agent",
            agent_id="agent-renewals",
            parent_agent_id="agent-main",
            name="RenewalsAgent",
            display_name="Renewals",
            tool_count=0,
        ),
    ]
    lane_ids = {
        "agent-main": "conv_lane_main",
        "agent-renewals": "conv_lane_renewals",
    }
    deleted_ids = []
    lane_origin_ids = []
    now = datetime.utcnow()

    async def fake_resolve_candidates(candidate_ids):
        assert candidate_ids == [candidate.id for candidate in candidates]
        return candidates

    async def fake_create_conversation(**kwargs):
        is_lane = _is_agent_lab_child_metadata(kwargs["metadata"])
        if is_lane:
            assert kwargs["origin_type"] == AGENT_LAB_ORIGIN_TYPE
            lane_origin_ids.append(kwargs["origin_id"])
            if kwargs["agent_id"] == "agent-research":
                raise RuntimeError("lane failed")
        conversation_id = lane_ids[kwargs["agent_id"]] if is_lane else "conv_lab"
        return ConversationData(
            id=conversation_id,
            owner_user_id=kwargs["owner_user_id"],
            title=kwargs["title"],
            agent_id=kwargs["agent_id"],
            origin_type=kwargs["origin_type"],
            origin_id=kwargs.get("origin_id"),
            metadata=kwargs["metadata"],
            created_at=now,
            updated_at=now,
            is_active=True,
        )

    async def fake_delete_conversation(conversation_id):
        deleted_ids.append(conversation_id)
        return True

    async def fake_get_conversation(conversation_id):
        return SimpleNamespace(id=conversation_id)

    async def fake_update_conversation(*args, **kwargs):
        raise AssertionError("session metadata should not update after lane creation fails")

    monkeypatch.setattr("app.endpoints.agent_lab._resolve_candidates", fake_resolve_candidates)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.create_conversation", fake_create_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", fake_get_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.delete_conversation", fake_delete_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update_conversation)

    with pytest.raises(RuntimeError, match="lane failed"):
        await create_agent_lab_session(
            AgentLabCreateSessionRequest(candidate_ids=[candidate.id for candidate in candidates]),
            SimpleNamespace(user_id="auth0|user"),
        )

    assert deleted_ids == ["conv_lane_renewals", "conv_lane_main", "conv_lab"]
    assert len(lane_origin_ids) == 3
    assert len(set(lane_origin_ids)) == 3
    assert all(origin_id.startswith(f"{AGENT_LAB_METADATA_KEY}:") for origin_id in lane_origin_ids)


@pytest.mark.asyncio
async def test_create_session_materializes_one_lane_per_candidate_in_request_order(monkeypatch):
    candidates = [
        AgentLabCandidate(
            id="agent-main",
            kind="agent",
            agent_id="agent-main",
            name="MainAgent",
            display_name="Main Agent",
            tool_count=0,
        ),
        AgentLabCandidate(
            id="agent-research",
            kind="sub_agent",
            agent_id="agent-research",
            parent_agent_id="agent-main",
            name="ResearchAgent",
            display_name="Research",
            tool_count=0,
        ),
        AgentLabCandidate(
            id="agent-records",
            kind="sub_agent",
            agent_id="agent-records",
            parent_agent_id="agent-main",
            name="RecordsAgent",
            display_name="Records",
            tool_count=0,
        ),
    ]
    now = datetime.utcnow()
    created_conversations = []
    seed = AgentLabSeed(
        source_conversation_id="source-conversation",
        source_assistant_part_id="assistant-part",
        source_user_part_id="user-part",
        source_agent_id="agent-main",
        prompt="Original prompt",
        response="Original answer",
    )
    add_system_event_part = AsyncMock()

    async def fake_resolve_candidates(candidate_ids):
        assert candidate_ids == [candidate.id for candidate in candidates]
        return candidates

    async def fake_create_conversation(**kwargs):
        created_conversations.append(kwargs)
        is_lane = _is_agent_lab_child_metadata(kwargs["metadata"])
        conversation_id = f"conv_lane_{kwargs['agent_id']}" if is_lane else "conv_lab"
        return ConversationData(
            id=conversation_id,
            owner_user_id=kwargs["owner_user_id"],
            title=kwargs["title"],
            agent_id=kwargs["agent_id"],
            origin_type=kwargs["origin_type"],
            origin_id=kwargs.get("origin_id"),
            metadata=kwargs["metadata"],
            created_at=now,
            updated_at=now,
            is_active=True,
        )

    async def fake_update_conversation(conversation_id, **kwargs):
        assert conversation_id == "conv_lab"
        assert kwargs["metadata"]["agent_lab"]["title_mode"] == "auto"
        return ConversationData(
            id="conv_lab",
            owner_user_id="auth0|user",
            title="New Conversation",
            agent_id="agent-main",
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata=kwargs["metadata"],
            created_at=now,
            updated_at=now,
            is_active=True,
        )

    monkeypatch.setattr("app.endpoints.agent_lab._resolve_candidates", fake_resolve_candidates)
    monkeypatch.setattr("app.endpoints.agent_lab._load_agent_lab_seed", AsyncMock(return_value=seed))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.create_conversation", fake_create_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)

    session = await create_agent_lab_session(
        AgentLabCreateSessionRequest(
            candidate_ids=[candidate.id for candidate in candidates],
            seed=AgentLabSeedRequest(
                source_conversation_id=seed.source_conversation_id,
                source_assistant_part_id=seed.source_assistant_part_id,
                source_user_part_id=seed.source_user_part_id,
                source_agent_id=seed.source_agent_id,
            ),
        ),
        SimpleNamespace(user_id="auth0|user"),
    )

    assert session.id == "conv_lab"
    assert session.source_conversation_id == "source-conversation"
    assert session.source_seed is not None
    assert session.source_seed.source_assistant_part_id == "assistant-part"
    assert session.source_seed.source_user_part_id == "user-part"
    assert session.title == "New Conversation"
    assert [candidate.id for candidate in session.candidates] == [candidate.id for candidate in candidates]
    assert [(lane.candidate_id, lane.conversation_id) for lane in session.lanes] == [
        ("agent-main", "conv_lane_agent-main"),
        ("agent-research", "conv_lane_agent-research"),
        ("agent-records", "conv_lane_agent-records"),
    ]
    assert created_conversations[0]["title"] == "New Conversation"
    assert created_conversations[0]["metadata"]["agent_lab"]["title_mode"] == "auto"
    assert [call["title"] for call in created_conversations[1:]] == [
        "Agent Lab - Main Agent",
        "Agent Lab - Research",
        "Agent Lab - Records",
    ]
    assert session.messages[0].prompt == "Original prompt"
    assert session.messages[0].lanes[0].content == "Original answer"
    assert session.messages[0].lanes[0].observed is True
    assert session.messages[0].lanes[0].status == "completed"
    assert session.messages[0].lanes[1].status == "idle"
    add_system_event_part.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_session_preserves_explicit_title(monkeypatch):
    candidates = [
        AgentLabCandidate(
            id="agent-main",
            kind="agent",
            agent_id="agent-main",
            name="MainAgent",
            display_name="Main Agent",
            tool_count=0,
        ),
        AgentLabCandidate(
            id="agent-research",
            kind="sub_agent",
            agent_id="agent-research",
            parent_agent_id="agent-main",
            name="ResearchAgent",
            display_name="Research",
            tool_count=0,
        ),
    ]
    now = datetime.utcnow()
    created_conversations = []

    async def fake_resolve_candidates(candidate_ids):
        assert candidate_ids == [candidate.id for candidate in candidates]
        return candidates

    async def fake_create_conversation(**kwargs):
        created_conversations.append(kwargs)
        is_lane = _is_agent_lab_child_metadata(kwargs["metadata"])
        conversation_id = f"lane_{kwargs['agent_id']}" if is_lane else "conv_lab"
        return ConversationData(
            id=conversation_id,
            owner_user_id=kwargs["owner_user_id"],
            title=kwargs["title"],
            agent_id=kwargs["agent_id"],
            origin_type=kwargs["origin_type"],
            origin_id=kwargs.get("origin_id"),
            metadata=kwargs["metadata"],
            created_at=now,
            updated_at=now,
            is_active=True,
        )

    async def fake_update_conversation(conversation_id, **kwargs):
        assert conversation_id == "conv_lab"
        assert kwargs["metadata"]["agent_lab"]["title_mode"] == "manual"
        return ConversationData(
            id="conv_lab",
            owner_user_id="auth0|user",
            title="Renewal comparison",
            agent_id="agent-main",
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata=kwargs["metadata"],
            created_at=now,
            updated_at=now,
            is_active=True,
        )

    monkeypatch.setattr("app.endpoints.agent_lab._resolve_candidates", fake_resolve_candidates)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.create_conversation", fake_create_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update_conversation)

    session = await create_agent_lab_session(
        AgentLabCreateSessionRequest(
            title="Renewal comparison", candidate_ids=[candidate.id for candidate in candidates]
        ),
        SimpleNamespace(user_id="auth0|user"),
    )

    assert session.title == "Renewal comparison"
    assert created_conversations[0]["title"] == "Renewal comparison"
    assert created_conversations[0]["metadata"]["agent_lab"]["title_mode"] == "manual"
    assert [call["title"] for call in created_conversations[1:]] == [
        "Renewal comparison - Main Agent",
        "Renewal comparison - Research",
    ]


@pytest.mark.asyncio
async def test_create_session_cleans_up_when_metadata_update_returns_none(monkeypatch):
    candidates = [
        AgentLabCandidate(
            id="agent-main",
            kind="agent",
            agent_id="agent-main",
            name="MainAgent",
            display_name="Main Agent",
            tool_count=0,
        ),
        AgentLabCandidate(
            id="agent-research",
            kind="sub_agent",
            agent_id="agent-research",
            parent_agent_id="agent-main",
            name="ResearchAgent",
            display_name="Research",
            tool_count=0,
        ),
    ]
    lane_ids = {
        "agent-main": "conv_lane_main",
        "agent-research": "conv_lane_research",
    }
    deleted_ids = []
    now = datetime.utcnow()

    async def fake_resolve_candidates(candidate_ids):
        assert candidate_ids == [candidate.id for candidate in candidates]
        return candidates

    async def fake_create_conversation(**kwargs):
        is_lane = _is_agent_lab_child_metadata(kwargs["metadata"])
        conversation_id = lane_ids[kwargs["agent_id"]] if is_lane else "conv_lab"
        return ConversationData(
            id=conversation_id,
            owner_user_id=kwargs["owner_user_id"],
            title=kwargs["title"],
            agent_id=kwargs["agent_id"],
            origin_type=kwargs["origin_type"],
            origin_id=kwargs.get("origin_id"),
            metadata=kwargs["metadata"],
            created_at=now,
            updated_at=now,
            is_active=True,
        )

    async def fake_get_conversation(conversation_id):
        return SimpleNamespace(id=conversation_id)

    async def fake_delete_conversation(conversation_id):
        deleted_ids.append(conversation_id)
        return True

    async def fake_update_conversation(*args, **kwargs):
        return None

    monkeypatch.setattr("app.endpoints.agent_lab._resolve_candidates", fake_resolve_candidates)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.create_conversation", fake_create_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", fake_get_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.delete_conversation", fake_delete_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.update_conversation", fake_update_conversation)

    with pytest.raises(RuntimeError, match="was not updated"):
        await create_agent_lab_session(
            AgentLabCreateSessionRequest(candidate_ids=[candidate.id for candidate in candidates]),
            SimpleNamespace(user_id="auth0|user"),
        )

    assert deleted_ids == ["conv_lane_research", "conv_lane_main", "conv_lab"]


@pytest.mark.asyncio
async def test_cleanup_agent_lab_conversations_logs_delete_failures(monkeypatch):
    deleted_ids = []
    warning = Mock()

    async def fake_delete_conversation(conversation_id):
        deleted_ids.append(conversation_id)
        if conversation_id == "conv_lane":
            raise RuntimeError("delete failed")
        return True

    async def fake_get_conversation(conversation_id):
        return SimpleNamespace(id=conversation_id)

    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", fake_get_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.delete_conversation", fake_delete_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.logger.warning", warning)

    await _cleanup_agent_lab_conversations(["conv_parent", "conv_lane"])

    assert deleted_ids == ["conv_lane", "conv_parent"]
    warning.assert_called_once_with(
        "Failed to delete Agent Lab conversation during cleanup: conv_lane",
        event="agent_lab_cleanup_failed",
        data={
            "conversation_id": "conv_lane",
            "error": "delete failed",
            "error_type": "RuntimeError",
        },
    )


@pytest.mark.asyncio
async def test_cleanup_agent_lab_conversations_skips_missing_conversations(monkeypatch):
    deleted_ids = []
    info = Mock()

    async def fake_get_conversation(conversation_id):
        if conversation_id == "conv_missing":
            return None
        return SimpleNamespace(id=conversation_id)

    async def fake_delete_conversation(conversation_id):
        deleted_ids.append(conversation_id)
        return True

    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", fake_get_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.delete_conversation", fake_delete_conversation)
    monkeypatch.setattr("app.endpoints.agent_lab.logger.info", info)

    await _cleanup_agent_lab_conversations(["conv_parent", "conv_missing"])

    assert deleted_ids == ["conv_parent"]
    info.assert_called_once_with(
        "Skipping missing Agent Lab conversation during cleanup: conv_missing",
        event="agent_lab_cleanup_missing",
        data={"conversation_id": "conv_missing"},
    )


@pytest.mark.asyncio
async def test_create_message_returns_timezone_aware_created_at(monkeypatch):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
                "title_mode": "manual",
                "candidates": [
                    {
                        "id": "agent-main",
                        "kind": "agent",
                        "agent_id": "agent-main",
                        "name": "MainAgent",
                        "display_name": "Main Agent",
                        "runtime_overrides": {"temperature": 0.2},
                    },
                    {
                        "id": "agent-research",
                        "kind": "sub_agent",
                        "agent_id": "agent-research",
                        "name": "ResearchAgent",
                        "display_name": "Research",
                    },
                ],
                "lanes": [
                    {
                        "candidate_id": "agent-main",
                        "conversation_id": "conv_lane_main",
                    },
                    {
                        "candidate_id": "agent-research",
                        "conversation_id": "conv_lane_research",
                    },
                ],
            }
        },
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    add_system_event_part = AsyncMock()
    info = Mock()

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        assert session_id == "conv_lab"
        assert user_id == "auth0|user"
        assert access_level == "editor"
        return session

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab.logger.info", info)

    response = await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Compare these"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    assert response.message.created_at.endswith("+00:00")
    assert all(lane.status == "dispatch_pending" for lane in response.message.lanes)
    persisted_lanes = add_system_event_part.await_args.kwargs["extra_metadata"]["lanes"]
    assert persisted_lanes[0]["runtime_overrides"] == {"temperature": 0.2}
    assert add_system_event_part.await_count == 1
    info.assert_called_once_with(
        f"Created Agent Lab message: {response.message.id}",
        event="agent_lab_message_created",
        data={
            "session_id": "conv_lab",
            "message_id": response.message.id,
            "user_id": "auth0|user",
            "lane_count": 2,
        },
    )


@pytest.mark.asyncio
async def test_create_message_runs_all_configured_lanes(monkeypatch):
    candidates = [
        _mutation_candidate("main"),
        _mutation_candidate("research"),
        _mutation_candidate("records"),
    ]
    lanes = [
        AgentLabLane(candidate_id=candidate.id, conversation_id=f"lane-{candidate.id}") for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=False)
    add_system_event_part = AsyncMock()

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab._schedule_agent_lab_title_generation", AsyncMock())

    response = await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Run every configured lane"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    assert [lane.candidate_id for lane in response.message.lanes] == ["main", "research", "records"]
    persisted_lanes = add_system_event_part.await_args.kwargs["extra_metadata"]["lanes"]
    assert [lane["candidate_id"] for lane in persisted_lanes] == ["main", "research", "records"]


@pytest.mark.asyncio
async def test_create_seeded_message_scope_always_includes_original_lane(monkeypatch):
    candidates = [_mutation_candidate("main"), _mutation_candidate("research"), _mutation_candidate("records")]
    lanes = [
        AgentLabLane(candidate_id=candidate.id, conversation_id=f"lane-{candidate.id}") for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=True)
    add_system_event_part = AsyncMock()

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab._schedule_agent_lab_title_generation", AsyncMock())

    response = await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Run every seeded lane"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    assert [lane.candidate_id for lane in response.message.lanes] == ["main", "research", "records"]


@pytest.mark.asyncio
async def test_create_message_rejects_legacy_sessions_over_three_candidates(monkeypatch):
    candidates = [_mutation_candidate(candidate_id) for candidate_id in ["main", "research", "records", "renewals"]]
    lanes = [
        AgentLabLane(candidate_id=candidate.id, conversation_id=f"lane-{candidate.id}") for candidate in candidates
    ]
    conversation = _mutation_conversation(candidates, lanes, seeded=False)

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", AsyncMock(return_value=conversation))

    with pytest.raises(HTTPException, match="cannot run more than 3 candidates") as exc_info:
        await create_agent_lab_message(
            AgentLabCreateMessageRequest(message="Do not run an over-cap session"),
            "conv_lab",
            SimpleNamespace(user_id="auth0|user"),
        )

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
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
                AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
                "candidates": [
                    {
                        "id": "agent-main",
                        "kind": "agent",
                        "agent_id": "agent-main",
                        "name": "MainAgent",
                        "display_name": "Main Agent",
                    },
                    {
                        "id": "agent-research",
                        "kind": "sub_agent",
                        "agent_id": "agent-research",
                        "name": "ResearchAgent",
                        "display_name": "Research",
                    },
                ],
                "lanes": [
                    {
                        "candidate_id": "agent-main",
                        "conversation_id": "conv_lane_main",
                    },
                    {
                        "candidate_id": "agent-research",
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

    add_system_event_part = AsyncMock()
    set_title = AsyncMock(return_value=None)

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab.title_service.set_title", set_title)
    monkeypatch.setattr("app.endpoints.agent_lab.generate_title_background", fake_generate_title_background)
    monkeypatch.setattr("app.endpoints.agent_lab.fire_and_forget", fake_fire_and_forget)
    monkeypatch.setattr("app.endpoints.conversation_title_generation.logger.warning", warning)

    await create_agent_lab_message(
        AgentLabCreateMessageRequest(message="Compare renewal risk for Acme"),
        "conv_lab",
        SimpleNamespace(user_id="auth0|user", runtime_budget_context=None),
    )

    set_title.assert_awaited_once_with("conv_lab", "New Conversation")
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


@pytest.mark.asyncio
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
                AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
                "title_mode": "manual",
                "candidates": [
                    {
                        "id": "agent-main",
                        "kind": "agent",
                        "agent_id": "agent-main",
                        "name": "MainAgent",
                        "display_name": "Main Agent",
                    },
                    {
                        "id": "agent-research",
                        "kind": "sub_agent",
                        "agent_id": "agent-research",
                        "name": "ResearchAgent",
                        "display_name": "Research",
                    },
                ],
                "lanes": [
                    {
                        "candidate_id": "agent-main",
                        "conversation_id": "conv_lane_main",
                    },
                    {
                        "candidate_id": "agent-research",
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

    add_system_event_part = AsyncMock()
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


@pytest.mark.asyncio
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
                AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
                "candidates": [],
                "lanes": [],
            }
        },
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    add_system_event_part = AsyncMock()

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


@pytest.mark.asyncio
async def test_update_message_lane_persists_new_lane_message_id(monkeypatch):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE, candidates=[], lanes=[]),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    part = ConversationPartData(
        id="labmsg_existing",
        conversation_id="conv_lab",
        part_type="system_event",
        seq=7,
        content="Compare these",
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": None,
            "custom": "preserved",
            "lanes": [
                {
                    "candidate_id": "agent-main",
                    "conversation_id": "conv_lane_main",
                    "message_id": "labmsg_existing_0",
                },
                {
                    "candidate_id": "agent-research",
                    "conversation_id": "conv_lane_research",
                    "message_id": "labmsg_existing_1",
                },
            ],
        },
    )
    add_system_event_part = AsyncMock()
    info = Mock()

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        assert session_id == "conv_lab"
        assert user_id == "auth0|user"
        assert access_level == "editor"
        return session

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    get_conversation_part = AsyncMock(return_value=part)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation_part", get_conversation_part)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)
    monkeypatch.setattr("app.endpoints.agent_lab.logger.info", info)

    response = await update_agent_lab_message_lane(
        AgentLabUpdateMessageLaneRequest(message_id="labmsg_existing_0_retry"),
        "conv_lab",
        "labmsg_existing",
        "agent-main",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert response.lane.message_id == "labmsg_existing_0_retry"
    get_conversation_part.assert_awaited_once_with("labmsg_existing", conversation_id="conv_lab")
    add_system_event_part.assert_awaited_once()
    call_kwargs = add_system_event_part.await_args.kwargs
    assert call_kwargs["conversation_id"] == "conv_lab"
    assert call_kwargs["content"] == "Compare these"
    assert call_kwargs["part_id"] == "labmsg_existing"
    metadata = call_kwargs["extra_metadata"]
    assert metadata["custom"] == "preserved"
    assert metadata["message_id"] == "labmsg_existing"
    assert metadata["lanes"] == [
        {
            "candidate_id": "agent-main",
            "conversation_id": "conv_lane_main",
            "message_id": "labmsg_existing_0_retry",
            "recommended": False,
            "recommended_reason": None,
        },
        {
            "candidate_id": "agent-research",
            "conversation_id": "conv_lane_research",
            "message_id": "labmsg_existing_1",
            "recommended": False,
            "recommended_reason": None,
        },
    ]
    info.assert_called_once_with(
        "Updated Agent Lab message lane: labmsg_existing/agent-main",
        event="agent_lab_message_lane_updated",
        data={
            "session_id": "conv_lab",
            "message_id": "labmsg_existing",
            "candidate_id": "agent-main",
            "lane_message_id": "labmsg_existing_0_retry",
            "recommended": False,
            "recommended_reason_present": False,
            "recommended_reason_characters": 0,
            "user_id": "auth0|user",
        },
    )

    part.extra_metadata["lanes"][0]["observed"] = True
    part.extra_metadata["lanes"][0]["content"] = "Original answer"
    response = await update_agent_lab_message_lane(
        AgentLabUpdateMessageLaneRequest(message_id="labmsg_existing_0", recommended=True),
        "conv_lab",
        "labmsg_existing",
        "agent-main",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert response.lane.recommended is True
    assert response.lane.message_id == "labmsg_existing_0"
    assert add_system_event_part.await_count == 2

    with pytest.raises(HTTPException) as exc_info:
        await update_agent_lab_message_lane(
            AgentLabUpdateMessageLaneRequest(message_id="attempted-content-replacement", recommended=True),
            "conv_lab",
            "labmsg_existing",
            "agent-main",
            SimpleNamespace(user_id="auth0|user"),
        )

    assert exc_info.value.status_code == 409
    assert add_system_event_part.await_count == 2


@pytest.mark.asyncio
async def test_update_message_lane_persists_single_recommended_lane(monkeypatch):
    now = datetime.utcnow()
    session = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE, candidates=[], lanes=[]),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    part = ConversationPartData(
        id="labmsg_existing",
        conversation_id="conv_lab",
        part_type="system_event",
        seq=7,
        content="Compare these",
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": "labmsg_existing",
            "lanes": [
                {
                    "candidate_id": "agent-main",
                    "conversation_id": "conv_lane_main",
                    "message_id": "labmsg_existing_0",
                    "recommended": True,
                    "recommended_reason": "Earlier pick",
                },
                {
                    "candidate_id": "agent-research",
                    "conversation_id": "conv_lane_research",
                    "message_id": "labmsg_existing_1",
                },
            ],
        },
    )
    add_system_event_part = AsyncMock()

    async def fake_require_session(session_id, user_id, *, access_level="viewer"):
        assert session_id == "conv_lab"
        assert user_id == "auth0|user"
        assert access_level == "editor"
        return session

    monkeypatch.setattr("app.endpoints.agent_lab._require_agent_lab_session", fake_require_session)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_conversation_part", AsyncMock(return_value=part)
    )
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.add_system_event_part", add_system_event_part)

    response = await update_agent_lab_message_lane(
        AgentLabUpdateMessageLaneRequest(
            message_id="labmsg_existing_1",
            recommended=True,
            recommended_reason="More complete answer",
        ),
        "conv_lab",
        "labmsg_existing",
        "agent-research",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert response.lane.recommended is True
    assert response.lane.recommended_reason == "More complete answer"
    add_system_event_part.assert_awaited_once()
    metadata = add_system_event_part.await_args.kwargs["extra_metadata"]
    assert [set(lane) for lane in metadata["lanes"]] == [
        {"candidate_id", "conversation_id", "message_id", "recommended", "recommended_reason"},
        {"candidate_id", "conversation_id", "message_id", "recommended", "recommended_reason"},
    ]
    assert metadata["lanes"] == [
        {
            "candidate_id": "agent-main",
            "conversation_id": "conv_lane_main",
            "message_id": "labmsg_existing_0",
            "recommended": False,
            "recommended_reason": None,
        },
        {
            "candidate_id": "agent-research",
            "conversation_id": "conv_lane_research",
            "message_id": "labmsg_existing_1",
            "recommended": True,
            "recommended_reason": "More complete answer",
        },
    ]

    part.extra_metadata = {
        "agent_lab_event": "message",
        "message_id": "labmsg_existing",
        "lanes": [
            {
                "candidate_id": "agent-main",
                "conversation_id": "conv_lane_main",
                "message_id": "labmsg_existing_0",
                "recommended": True,
                "recommended_reason": "Earlier pick",
            },
            {
                "candidate_id": "agent-research",
                "conversation_id": "conv_lane_research",
                "message_id": "labmsg_existing_1",
            },
        ],
    }
    add_system_event_part.reset_mock()

    response = await update_agent_lab_message_lane(
        AgentLabUpdateMessageLaneRequest(
            message_id="labmsg_existing_0",
            recommended=False,
            recommended_reason="Ignored when cleared",
        ),
        "conv_lab",
        "labmsg_existing",
        "agent-main",
        SimpleNamespace(user_id="auth0|user"),
    )

    assert response.lane.recommended is False
    assert response.lane.recommended_reason is None
    add_system_event_part.assert_awaited_once()
    metadata = add_system_event_part.await_args.kwargs["extra_metadata"]
    assert [set(lane) for lane in metadata["lanes"]] == [
        {"candidate_id", "conversation_id", "message_id", "recommended", "recommended_reason"},
        {"candidate_id", "conversation_id", "message_id", "recommended", "recommended_reason"},
    ]
    assert metadata["lanes"] == [
        {
            "candidate_id": "agent-main",
            "conversation_id": "conv_lane_main",
            "message_id": "labmsg_existing_0",
            "recommended": False,
            "recommended_reason": None,
        },
        {
            "candidate_id": "agent-research",
            "conversation_id": "conv_lane_research",
            "message_id": "labmsg_existing_1",
            "recommended": False,
            "recommended_reason": None,
        },
    ]


@pytest.mark.asyncio
async def test_require_agent_lab_session_distinguishes_missing_conversation(monkeypatch):
    require_access = AsyncMock()
    get_conversation = AsyncMock(return_value=None)

    monkeypatch.setattr("app.endpoints.agent_lab.require_conversation_access", require_access)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.get_conversation", get_conversation)

    with pytest.raises(HTTPException) as exc_info:
        await _require_agent_lab_session("conv_missing", "auth0|user")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Agent Lab session 'conv_missing' not found"


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_require_agent_lab_session_rejects_agent_lab_child_metadata(monkeypatch):
    require_access = AsyncMock()
    get_conversation = AsyncMock(
        return_value=ConversationData(
            id="conv_lane",
            owner_user_id="auth0|user",
            title="Agent Lab - Research",
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata=_agent_lab_metadata(AGENT_LAB_CHILD_RECORD_TYPE, session_id="conv_lab"),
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


@pytest.mark.asyncio
async def test_agent_lab_candidates_include_all_visible_agents_and_sub_agents(monkeypatch):
    main_agent = AgentConfig(
        id="agent-main",
        name="MainAgent",
        display_name="Main Agent",
        description="Main",
        is_system_agent=True,
        retrieval_mode="tool_calls",
    )
    slack_agent = AgentConfig(
        id="agent-slack",
        name="SlackAgent",
        display_name="Slack Agent",
        description="Slack",
        is_system_agent=True,
    )
    research_agent = AgentConfig(
        id="agent-research",
        name="ResearchAgent",
        display_name="Research",
        description="Research",
        is_system_agent=True,
    )
    custom_agent = AgentConfig(
        id="agent-custom",
        name="Fresh Customer Agent",
        display_name="Fresh Customer Agent",
        description="Created in the UI",
        is_system_agent=False,
    )
    custom_sub_agent = AgentConfig(
        id="agent-custom-sub",
        name="Fresh Customer Sub Agent",
        display_name="Fresh Customer Sub Agent",
        description="Created as a child",
        is_system_agent=False,
        metadata={"ui_created": True},
    )
    disabled_sub_agent = AgentConfig(
        id="agent-disabled-sub",
        name="Disabled Sub Agent",
        display_name="Disabled Sub Agent",
        is_system_agent=False,
        metadata={"ui_created": True},
    )
    council_agent = AgentConfig(
        id="agent-council",
        name="ModelCouncilAgent",
        display_name="Council Member",
        is_system_agent=True,
    )
    agents = [
        main_agent,
        slack_agent,
        research_agent,
        custom_agent,
        custom_sub_agent,
        disabled_sub_agent,
        council_agent,
    ]

    class FakeDatabase:
        async def list_agents(self, *, limit, active_only):
            assert limit is None
            assert active_only is True
            return agents

    async def fake_get_database():
        return FakeDatabase()

    async def fake_display_name_overrides():
        return {"Fresh Customer Agent": "Fresh Customer Agent Override"}

    async def fake_parent_ids_by_child(_child_ids=None):
        return {
            "agent-research": ["agent-main", "agent-slack"],
            "agent-custom-sub": ["agent-main"],
        }

    monkeypatch.setattr("app.endpoints.agent_lab.get_database", fake_get_database)
    monkeypatch.setattr("app.endpoints.agent_lab.get_agent_display_name_overrides", fake_display_name_overrides)
    monkeypatch.setattr(
        "app.endpoints.agent_lab.SubAgentService.list_active_parent_ids_by_child",
        fake_parent_ids_by_child,
    )
    monkeypatch.setattr("app.endpoints.agent_lab._internal_system_sub_agent_names", lambda: {"ModelCouncilAgent"})

    candidates = await _agent_lab_candidates()
    candidates_by_id = {candidate.id: candidate for candidate in candidates}

    assert [candidate.id for candidate in candidates] == [
        "agent-main",
        "agent-slack",
        "agent-research",
        "agent-custom",
        "agent-custom-sub",
    ]
    assert candidates_by_id["agent-main"].kind == "agent"
    assert candidates_by_id["agent-main"].runtime_defaults.retrieval_mode == "tool_calls"
    assert candidates_by_id["agent-slack"].kind == "agent"
    assert candidates_by_id["agent-custom"].kind == "agent"
    assert candidates_by_id["agent-custom"].display_name == "Fresh Customer Agent Override"
    assert candidates_by_id["agent-research"].kind == "sub_agent"
    assert candidates_by_id["agent-research"].parent_agent_id == "agent-main"
    assert candidates_by_id["agent-custom-sub"].kind == "sub_agent"
    assert candidates_by_id["agent-custom-sub"].parent_agent_id == "agent-main"
    assert "agent-disabled-sub" not in candidates_by_id
    assert "agent-council" not in candidates_by_id


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides,expected", [({}, "automatic"), ({"retrieval_mode": "tool_calls"}, "tool_calls")])
async def test_promoting_lane_preserves_its_retrieval_policy(monkeypatch, overrides, expected):
    from app.endpoints import agent_lab

    source = AgentConfig(id="agent-main", name="Source", retrieval_mode="automatic")
    session = ConversationData(
        id="lab-session",
        owner_user_id="auth0|user",
        created_at=datetime(2026, 10, 23, tzinfo=timezone.utc),
        updated_at=datetime(2026, 10, 23, tzinfo=timezone.utc),
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            candidates=[
                {
                    "id": "agent-main",
                    "agent_id": "agent-main",
                    "kind": "agent",
                    "name": "Source",
                    "display_name": "Source",
                }
            ],
            lanes=[],
        ),
    )
    part = SimpleNamespace(
        extra_metadata={
            "lanes": [
                {
                    "candidate_id": "agent-main",
                    "conversation_id": "lane-conversation",
                    "message_id": "lane-message",
                    "runtime_overrides": overrides,
                }
            ]
        }
    )
    db = SimpleNamespace(
        get_agent=AsyncMock(return_value=source),
        get_skills=AsyncMock(return_value=[]),
        get_artifacts=AsyncMock(return_value=[]),
        get_knowledge_bases=AsyncMock(return_value=[]),
        get_guardrails=AsyncMock(return_value=[]),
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
    monkeypatch.setattr(agent_lab.SubAgentService, "create_sub_agent", create)
    monkeypatch.setattr(agent_lab, "bind_knowledge_base_scope_authority", AsyncMock())
    monkeypatch.setattr(agent_lab, "runtime_knowledge_base_assignment_authorizer", AsyncMock(return_value=None))

    result = await promote_agent_lab_lane(
        AgentLabPromotionRequest(name="Promoted", description="Tested agent"),
        Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
        session_id="lab-session",
        message_id="lab-message",
        candidate_id="agent-main",
        current_user=SimpleNamespace(user_id="auth0|user"),
    )

    assert result.agent_id == "promoted"
    assert create.await_args.kwargs["retrieval_mode"] == expected


@pytest.mark.asyncio
async def test_list_agent_lab_candidates_returns_candidate_response(monkeypatch):
    candidates = [
        AgentLabCandidate(
            id="agent-main",
            kind="agent",
            agent_id="agent-main",
            name="MainAgent",
            display_name="Main Agent",
            tool_count=0,
        )
    ]

    async def fake_agent_lab_candidates():
        return candidates

    monkeypatch.setattr("app.endpoints.agent_lab._agent_lab_candidates", fake_agent_lab_candidates)

    response = await list_agent_lab_candidates(SimpleNamespace(user_id="auth0|user"))

    assert response.candidates == candidates


@pytest.mark.asyncio
async def test_list_agent_lab_sessions_applies_pagination(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_lab",
        owner_user_id="auth0|user",
        title="Agent Lab",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE, candidates=[], lanes=[]),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    list_kwargs = {}
    count_kwargs = {}

    async def fake_list_conversations(**kwargs):
        list_kwargs.update(kwargs)
        return [conversation]

    async def fake_count_conversations(**kwargs):
        count_kwargs.update(kwargs)
        return 42

    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.list_conversations", fake_list_conversations)
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.count_conversations", fake_count_conversations)

    response = await list_agent_lab_sessions(
        SimpleNamespace(user_id="auth0|user"),
        limit=10,
        offset=20,
    )

    assert response.total == 42
    assert response.limit == 10
    assert response.offset == 20
    assert [session.id for session in response.sessions] == ["conv_lab"]
    assert list_kwargs == {
        "user_id": "auth0|user",
        "limit": 10,
        "offset": 20,
        "origin_type": AGENT_LAB_ORIGIN_TYPE,
        "metadata_contains": _agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE),
        "viewer_user_id": "auth0|user",
    }
    assert count_kwargs == {
        "user_id": "auth0|user",
        "origin_type": AGENT_LAB_ORIGIN_TYPE,
        "metadata_contains": _agent_lab_metadata(AGENT_LAB_SESSION_RECORD_TYPE),
        "viewer_user_id": "auth0|user",
    }


@pytest.mark.asyncio
async def test_list_agent_lab_sessions_uses_first_prompt_for_auto_title_and_preserves_manual_title(monkeypatch):
    now = datetime.utcnow()
    auto_conversation = ConversationData(
        id="conv_auto",
        owner_user_id="auth0|user",
        title="New Conversation",
        agent_id="agent-main",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            title_mode="auto",
            candidates=[],
            lanes=[],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    manual_conversation = auto_conversation.model_copy(
        update={
            "id": "conv_manual",
            "title": "Compare agents",
            "metadata": _agent_lab_metadata(
                AGENT_LAB_SESSION_RECORD_TYPE,
                title_mode="manual",
                candidates=[],
                lanes=[],
            ),
        }
    )
    first_prompts = AsyncMock(
        return_value={
            "conv_auto": "  Compare renewal risk\nfor enterprise accounts. ",
            "conv_manual": "Should not replace this title",
        }
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_conversations",
        AsyncMock(return_value=[auto_conversation, manual_conversation]),
    )
    monkeypatch.setattr("app.endpoints.agent_lab.ConversationService.count_conversations", AsyncMock(return_value=2))
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.get_first_conversation_part_contents", first_prompts
    )

    response = await list_agent_lab_sessions(SimpleNamespace(user_id="auth0|user"), limit=25, offset=0)

    assert [session.title for session in response.sessions] == [
        "Compare renewal risk for enterprise accounts.",
        "Compare agents",
    ]
    first_prompts.assert_awaited_once_with(
        ["conv_auto", "conv_manual"],
        part_type="system_event",
        extra_metadata_contains={"agent_lab_event": "message"},
        content_limit=120,
    )


@pytest.mark.asyncio
async def test_list_agent_lab_sessions_reads_legacy_target_session_as_read_only(monkeypatch):
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_conversations",
        AsyncMock(return_value=[_legacy_session_conversation()]),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.count_conversations",
        AsyncMock(return_value=1),
    )

    response = await list_agent_lab_sessions(SimpleNamespace(user_id="auth0|user"), limit=25, offset=0)

    session = response.sessions[0]
    assert session.id == "conv_legacy_lab"
    assert [candidate.id for candidate in session.candidates] == ["agent-main"]
    assert [lane.candidate_id for lane in session.lanes] == ["agent-main"]
    assert session.read_only is True


@pytest.mark.asyncio
async def test_list_agent_lab_sessions_keeps_deleted_candidate_with_zero_tool_count(monkeypatch):
    now = datetime.utcnow()
    conversation = ConversationData(
        id="conv_historical",
        owner_user_id="auth0|user",
        title="Historical Agent Lab",
        agent_id="agent-deleted",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            AGENT_LAB_SESSION_RECORD_TYPE,
            candidates=[
                {
                    "id": "agent-deleted",
                    "kind": "agent",
                    "agent_id": "agent-deleted",
                    "name": "DeletedAgent",
                    "display_name": "Deleted Agent",
                }
            ],
            lanes=[],
        ),
        created_at=now,
        updated_at=now,
        is_active=True,
    )

    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.list_conversations",
        AsyncMock(return_value=[conversation]),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.ConversationService.count_conversations",
        AsyncMock(return_value=1),
    )
    monkeypatch.setattr(
        "app.endpoints.agent_lab.get_active_agent_tool_assignments",
        AsyncMock(return_value={}),
    )

    response = await list_agent_lab_sessions(SimpleNamespace(user_id="auth0|user"), limit=25, offset=0)

    assert response.sessions[0].candidates[0].agent_id == "agent-deleted"
    assert response.sessions[0].candidates[0].tool_count == 0
    assert response.sessions[0].candidates[0].is_available is False
    assert response.sessions[0].read_only is True
