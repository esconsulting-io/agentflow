"""High-signal tests for the Agent Lab recommendation lifecycle seams."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import agent_lab
from framework.database.base import ConversationData
from framework.llm.model_registry import get_code_model_spec
from framework.models.agent_lab_recommendations import AgentLabEffectiveConfig, AgentLabFeedback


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


@pytest.mark.asyncio
async def test_recommendation_evidence_keeps_exact_source_parts_beyond_transcript_window(monkeypatch):
    session = _session_with_seed()
    source_conversation = session.model_copy(update={"id": "source-conversation", "agent_id": "agent-1"})
    source_user = SimpleNamespace(
        id="user-candidate",
        part_type="user",
        content="The request that produced the disliked answer",
        seq=151,
    )
    source_assistant = SimpleNamespace(
        id="assistant-candidate",
        part_type="agent_text",
        content="The answer the user sent to Lab",
        seq=152,
        call_id="call-source",
    )
    transcript = [
        SimpleNamespace(
            id=f"part-{index}",
            part_type="user" if index % 2 == 0 else "agent_text",
            content=f"visible part {index}",
            seq=index,
            output_data=None,
            error_info=None,
        )
        for index in range(150)
    ]

    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(
                id="agent-1",
                name="Test Agent",
                llm_config={"model": "openai/gpt-5.4"},
                enable_reflection=False,
                memory_policy=SimpleNamespace(model_dump=lambda: {}),
                model_dump=lambda **_kwargs: {
                    "id": "agent-1",
                    "name": "Test Agent",
                    "llm_config": {"model": "openai/gpt-5.4"},
                    "enable_reflection": False,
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
            "agent-1": SimpleNamespace(tool_ids=["tool-1"], tool_count=1),
        }

    async def get_trace(_conversation_id):
        return {
            "conversation_id": "source-conversation",
            "call_count": 3,
            "calls": [
                {
                    "call_id": "call-other",
                    "usage": {"success": False},
                    "request_snapshot": {
                        "messages": [{"role": "user", "content": "A different call"}],
                        "params": {"model": "openai/gpt-5.4", "temperature": 0.9},
                    },
                },
                {
                    "call_id": "call-source",
                    "usage": {"success": False},
                    "request_snapshot": {
                        "messages": [{"role": "user", "content": "The failed source attempt"}],
                        "params": {"model": "openai/gpt-5.4", "temperature": 0.8},
                    },
                },
                {
                    "call_id": "call-source",
                    "usage": {"success": True},
                    "request_snapshot": {
                        "messages": [{"role": "user", "content": "The source call"}],
                        "tools": [
                            {
                                "type": "function",
                                "function": {"name": "search", "parameters": {"type": "object"}},
                            }
                        ],
                        "params": {"model": "openai/gpt-5.4", "temperature": 0.2},
                    },
                },
            ],
        }

    async def get_execution_metrics(_conversation_id):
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

    class FakeTenantLlmService:
        async def get_model_policy(self, _tenant_id):
            return object()

    monkeypatch.setattr(agent_lab, "get_database", get_database)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation", get_conversation)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation_part", get_part)
    monkeypatch.setattr(agent_lab.ConversationService, "get_conversation_parts", get_parts)
    monkeypatch.setattr(agent_lab, "require_conversation_access", require_access)
    monkeypatch.setattr(agent_lab, "get_active_agent_tool_assignments", get_assignments)
    monkeypatch.setattr(agent_lab, "get_conversation_trace", get_trace)
    monkeypatch.setattr(agent_lab.ExecutionService, "get_conversation_metrics", get_execution_metrics)
    monkeypatch.setattr(agent_lab, "get_prompt_config_service", AsyncMock(return_value=FakePromptConfigService()))
    monkeypatch.setattr(agent_lab, "build_agent_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_lab, "get_tenant_llm_service", lambda: FakeTenantLlmService())
    monkeypatch.setattr(agent_lab, "get_available_chat_model_ids", lambda _policy: ["openai/gpt-5.4"])
    monkeypatch.setattr(agent_lab, "get_model_spec", get_code_model_spec)
    tool_definition = {
        "type": "function",
        "function": {"name": "search", "parameters": {"type": "object"}},
    }
    monkeypatch.setattr(
        agent_lab.ToolService,
        "list_tools",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id="tool-1",
                    name="search",
                    description="Search records",
                    source="custom",
                ),
                SimpleNamespace(
                    id="tool-2",
                    name="unassigned",
                    description="Must not be exposed",
                    source="custom",
                ),
            ]
        ),
    )
    monkeypatch.setattr(
        agent_lab,
        "tool_runtime_from_data",
        lambda _tool: SimpleNamespace(get_tool_definition=lambda: tool_definition),
    )

    snapshot = await agent_lab._build_agent_lab_recommendation_evidence(
        conversation=session,
        feedback=AgentLabFeedback(text="The answer was too vague."),
        current_user=SimpleNamespace(user_id="user-1", tenant_name="tenant-1"),
    )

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
    assert snapshot.observed_request_snapshot == snapshot.source_trace["calls"][2]["request_snapshot"]
    assert snapshot.available_options["tools"][0]["definition"] == tool_definition
    assert [tool["id"] for tool in snapshot.available_options["tools"]] == ["tool-1"]
    assert snapshot.available_options["models"] == ["openai/gpt-5.4"]
    assert snapshot.available_options["model_details"]["openai/gpt-5.4"]["supported_reasoning_efforts"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
    ]


@pytest.mark.asyncio
async def test_top_p_recommendation_override_rejects_models_without_support(monkeypatch):
    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(llm_config={"model": "openai/gpt-5.4", "temperature": 0.2})

        async def list_db_skills(self):
            return []

        async def list_db_artifacts(self):
            return []

        async def get_skills(self, _agent_id):
            return []

        async def get_artifacts(self, _agent_id):
            return []

    async def resolve_model(*args, **kwargs):
        return SimpleNamespace(model="openai/gpt-5.4")

    monkeypatch.setattr(agent_lab, "resolve_tenant_model", resolve_model)
    monkeypatch.setattr(agent_lab, "supports_top_p", lambda _model: False)
    monkeypatch.setattr(agent_lab.ToolService, "list_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_lab, "get_active_agent_tool_assignments", AsyncMock(return_value={}))

    with pytest.raises(HTTPException, match="does not support Top P"):
        await agent_lab._resolve_agent_lab_effective_config(
            AgentLabEffectiveConfig(runtime_overrides={"top_p": 0.5}),
            db=FakeDb(),
            agent_id="agent-1",
            tenant_id="tenant-1",
        )


@pytest.mark.asyncio
async def test_model_recommendation_override_is_tenant_validated_and_canonicalized(monkeypatch):
    class FakeDb:
        async def get_agent(self, _agent_id):
            return SimpleNamespace(llm_config={"model": "openai/gpt-5.4", "temperature": 0.2})

        async def list_db_skills(self):
            return []

        async def list_db_artifacts(self):
            return []

        async def get_skills(self, _agent_id):
            return []

        async def get_artifacts(self, _agent_id):
            return []

    async def resolve_model(*args, **kwargs):
        assert kwargs["allow_fallback"] is False
        return SimpleNamespace(model="provider/canonical-model")

    monkeypatch.setattr(agent_lab, "resolve_tenant_model", resolve_model)
    monkeypatch.setattr(agent_lab, "build_llm_config", lambda config, **_kwargs: config)
    monkeypatch.setattr(agent_lab.ToolService, "list_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_lab, "get_active_agent_tool_assignments", AsyncMock(return_value={}))

    resolved = await agent_lab._resolve_agent_lab_effective_config(
        AgentLabEffectiveConfig(runtime_overrides={"model": "openai/gpt-5.4"}),
        db=FakeDb(),
        agent_id="agent-1",
        tenant_id="tenant-1",
    )

    assert resolved.runtime_overrides["model"] == "provider/canonical-model"


@pytest.mark.asyncio
async def test_recommendation_resources_require_exact_assigned_ids(monkeypatch):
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
        return SimpleNamespace(model="openai/gpt-5.4")

    monkeypatch.setattr(agent_lab, "resolve_tenant_model", resolve_model)
    monkeypatch.setattr(
        agent_lab.ToolService,
        "list_tools",
        AsyncMock(return_value=[SimpleNamespace(id="tool-1", name="Search")]),
    )
    monkeypatch.setattr(
        agent_lab,
        "get_active_agent_tool_assignments",
        AsyncMock(return_value={"agent-1": SimpleNamespace(tool_ids=["tool-1"])}),
    )

    with pytest.raises(HTTPException, match="unknown skills"):
        await agent_lab._resolve_agent_lab_effective_config(
            AgentLabEffectiveConfig(skills=["Grounding"]),
            db=FakeDb(),
            agent_id="agent-1",
            tenant_id="tenant-1",
        )


@pytest.mark.asyncio
async def test_prompt_block_resolution_preserves_optional_fields_for_change_contract(monkeypatch):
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
        agent_lab,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
    )
    monkeypatch.setattr(agent_lab, "build_llm_config", lambda config, **_kwargs: config)
    monkeypatch.setattr(agent_lab.ToolService, "list_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_lab, "get_active_agent_tool_assignments", AsyncMock(return_value={}))

    resolved = await agent_lab._resolve_agent_lab_effective_config(
        AgentLabEffectiveConfig(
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
    )

    assert resolved.prompt_blocks == [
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


def test_duplicate_agent_slots_use_one_canonical_id_rule():
    candidate = agent_lab.AgentLabCandidate(
        id="agent-1",
        kind="agent",
        agent_id="agent-1",
        name="Agent",
        display_name="Agent",
        description="",
        tool_count=0,
    )

    first = agent_lab._candidate_with_next_slot_id(candidate, [])
    second = agent_lab._candidate_with_next_slot_id(candidate, [first])

    assert first.id == "agent-1"
    assert second.id == "agent-1__agent_lab_slot_2"
