from datetime import datetime
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from agentflow_core.agents.tool_runners import _apply_delegated_agent_memory
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.scoped_runtime import effective_memory_policy
from agentflow_core.memory.auto_recall import AutoRecallOutcome
from agentflow_core.memory.recall import MemoryRecallMatch
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection


def test_agent_config_owns_generation_and_memory_defaults() -> None:
    default_config = AgentConfig(name="DefaultAgent")
    assert default_config.llm_config == {}

    config = AgentConfig(
        name="ResearchAgent",
        llm_config={
            "model": "xai/grok-4",
            "max_tokens": 2400,
            "top_p": 0.8,
            "frequency_penalty": 0.2,
            "presence_penalty": -0.1,
        },
        memory_policy={"archival_auto_recall": True},
    )

    assert config.llm_config["max_tokens"] == 2400
    assert config.llm_config["top_p"] == 0.8
    assert config.memory_policy.archival_auto_recall is True
    assert config.memory_policy.conversation_auto_recall is False


def test_agent_config_rejects_new_unsupported_top_p() -> None:
    with pytest.raises(ValidationError, match="does not support Top P overrides"):
        AgentConfig(
            name="ResearchAgent",
            llm_config={"model": "openai/gpt-5.5", "top_p": 0.8},
        )


def test_explicit_memory_policy_overrides_agent_default() -> None:
    agent_policy = MemoryPolicy(archival_auto_recall=True)
    explicit = MemoryPolicy(conversation_auto_recall=True, min_score=0.4)

    assert (
        effective_memory_policy(agent_policy, explicit, None, memory_enabled=True, chat_search_enabled=True) == explicit
    )


def test_delegated_agent_inherits_kb_authority_without_root_assignment_selection() -> None:
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority((ScopeRef(provider="fabrikam", scope_type="hq", scope_id="north"),))
    )
    root_context = RuntimeContext(memory_enabled=True, knowledge_bases=None, knowledge_base_scope=projection)

    child_context = root_context.for_child_agent()

    assert child_context.knowledge_bases is None
    assert child_context.knowledge_base_scope == projection


async def test_delegated_agent_replaces_parent_recall_with_its_own_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def recall_child_memory(**_kwargs):
        return AutoRecallOutcome(
            (
                MemoryRecallMatch(
                    id="child-memory",
                    scope="agent",
                    agent_id="child-id",
                    kind="archival",
                    content="Child-owned context",
                    score=0.9,
                    updated_at=datetime.now(),
                ),
            )
        )

    monkeypatch.setattr(
        "agentflow_core.agents.tool_runners.auto_recall_archival_memory",
        recall_child_memory,
    )
    child_context = RuntimeContext(
        memory_enabled=True,
        archival_recall_items=[
            {
                "id": "parent-memory",
                "content": "Parent context",
                "source_conversation_id": None,
                "scope": "user",
                "agent_id": None,
            }
        ],
    )
    sub_agent = SimpleNamespace(
        name="child",
        _db_agent_id="child-id",
        config=SimpleNamespace(memory_policy=MemoryPolicy(archival_auto_recall=True)),
    )

    await _apply_delegated_agent_memory(
        child_context,
        sub_agent=sub_agent,
        query="customer renewal",
        user_id="user-id",
        conversation_id="conversation-id",
    )

    assert child_context.archival_recall_items == [
        {
            "id": "child-memory",
            "content": "Child-owned context",
            "source_conversation_id": None,
            "scope": "agent",
            "agent_id": "child-id",
        }
    ]
    assert child_context.memory_policy == sub_agent.config.memory_policy


async def test_delegated_agent_without_a_user_recalls_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a delegated run with no acting user queries memory or past chats: the stores would be asked for
    ``owner_user_id IS NULL`` rows, and the parent's recall must still be cleared."""

    store_queries: list[str] = []

    class _RecordingStore:
        # Recall swallows store failures, so the store records each query instead of raising.
        async def has_recallable_archival_memories(self, *_args, **_kwargs):
            store_queries.append("memories")
            return False

        async def search_conversations_for_recall(self, *_args, **_kwargs):
            store_queries.append("conversations")
            return []

    async def _database():
        return _RecordingStore()

    monkeypatch.setattr("agentflow_core.memory.prompt_memory.get_memory_store", _database)
    monkeypatch.setattr("agentflow_core.conversations.recall.get_database", _database)
    child_context = RuntimeContext(
        memory_enabled=True,
        chat_search_enabled=True,
        archival_recall_items=[
            {
                "id": "parent-memory",
                "content": "Parent context",
                "source_conversation_id": None,
                "scope": "user",
                "agent_id": None,
            }
        ],
    )
    sub_agent = SimpleNamespace(
        name="child",
        _db_agent_id="child-id",
        config=SimpleNamespace(
            memory_policy=MemoryPolicy(archival_auto_recall=True, conversation_auto_recall=True, min_score=0.0)
        ),
    )

    await _apply_delegated_agent_memory(
        child_context,
        sub_agent=sub_agent,
        query="customer renewal",
        user_id=None,
        conversation_id="conversation-id",
    )

    assert store_queries == []
    assert child_context.archival_recall_items == []
    assert child_context.memory_policy == sub_agent.config.memory_policy
