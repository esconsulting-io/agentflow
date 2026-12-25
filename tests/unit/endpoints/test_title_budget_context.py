import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents.conversation_title_service import ConversationTitleService
from agentflow_core.app import agent_start_service as execution
from agentflow_core.app.conversations import conversation_title_generation
from agentflow_core.app.endpoints.chat_preparation import ChatRunPreparation
from agentflow_core.budget.identity import canonical_budget_subject_key
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.conversation_management.conversation_service import ConversationData
from agentflow_core.database import conversation_title_store
from agentflow_core.database.connection import tenant_context
from agentflow_core.database.conversation_title_store import TitleState
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.plugins.budget_context import (
    BudgetContext,
    BudgetSubject,
    budget_context_scope,
    get_current_budget_context,
)


@pytest.mark.parametrize("funding", ["tenant", "hq_pool", "sealed"])
async def test_title_llm_uses_resolved_funder_at_provider_boundary(
    monkeypatch: pytest.MonkeyPatch, funding: str
) -> None:
    context = BudgetContext(
        provider="fabrikam",
        funderSubject=BudgetSubject(
            provider="fabrikam", subjectType="tenant" if funding == "tenant" else "hq_pool", subjectId=funding
        ),
    )
    # Titles are read and published through the durable title store; stub it so the test stays off the database.
    written: list[str] = []

    async def _read_state(conversation_id: str):
        return None, TitleState(mode="auto")

    async def _write_generated_title(conversation_id: str, title: str, *, user_seq=None, claim_token=None) -> bool:
        written.append(title)
        return True

    monkeypatch.setattr(conversation_title_store, "read_state", _read_state)
    monkeypatch.setattr(conversation_title_store, "write_generated_title", _write_generated_title)
    monkeypatch.setattr(conversation_title_store, "claim_refresh", AsyncMock(return_value="claim-token"))
    monkeypatch.setattr(conversation_title_store, "claim_initial_title", AsyncMock(return_value="claim-token"))
    monkeypatch.setattr(conversation_title_store, "release_refresh", AsyncMock())
    monkeypatch.setattr(
        "agentflow_core.agents.conversation_title_service.get_tenant_llm_service",
        lambda: SimpleNamespace(
            resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o-mini"))
        ),
    )
    observed: list[str] = []

    async def provider_completion(**kwargs):
        provider_context = kwargs["context"].budget_context
        assert provider_context is not None
        observed.append(canonical_budget_subject_key(provider_context))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Welcome phrase"))])

    service = ConversationTitleService(llm_service=SimpleNamespace(create_chat_completion=provider_completion))  # type: ignore[arg-type]
    monkeypatch.setattr(conversation_title_generation, "title_service", service)
    tasks: list[asyncio.Task] = []

    def schedule(coro, **_kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(execution, "fire_and_forget", schedule)
    prepared = ChatRunPreparation(
        agent_input="hello",
        capability_query="hello",
        request_context=RuntimeContext(memory_enabled=True, budget_context=context),
        conversation_history=[],
        should_auto_title=True,
        schedule_memory=False,
        initial_seq=0,
        seq_block_end=0 + 65535,
        user_seq=-1,
    )
    now = datetime.now(timezone.utc)
    conversation = ConversationData(
        id="conv_budget_title",
        origin_type="user_chat",
        user_id="title-owner",
        agent_id="agent-a",
        title="New Conversation",
        metadata={},
        created_at=now,
        updated_at=now,
    )
    original = tenant_budget_context("tenant-a")
    async with tenant_context("tenant-a"):
        with budget_context_scope(original):
            execution._schedule_auto_title_if_needed(
                prepared, conversation=conversation, user_settings={"general": {"titleRegenerationInterval": 5}}
            )
            assert get_current_budget_context() is original
            await asyncio.gather(*tasks)
            assert get_current_budget_context() is original
    assert observed == [canonical_budget_subject_key(context)]
    assert written == ["Welcome phrase"]
