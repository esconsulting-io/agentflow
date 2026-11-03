import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.endpoints import budget, conversation_title_generation, conversations, execution
from app.endpoints.chat_preparation import ChatRunPreparation
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from framework.budget.context import BudgetContext, BudgetSubject, budget_context_scope, get_current_budget_context
from framework.budget.identity import canonical_budget_subject_key
from framework.budget.providers import tenant_budget_context
from framework.execution.runtime_context import RuntimeContext
from framework.extensions import budget_context as extensions
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from framework.services import conversation_title_store
from framework.services.conversation_service import ConversationData
from framework.services.conversation_title_service import ConversationTitleService
from framework.services.conversation_title_store import TitleState
from framework.services.scoped_config_effective_service import EffectiveScopedConfig, ScopedConfigEffectiveService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["auto", "manual"])
@pytest.mark.parametrize("funding", ["tenant", "hq_pool", "sealed"])
async def test_title_llm_uses_resolved_funder_at_provider_boundary(
    monkeypatch: pytest.MonkeyPatch, surface: str, funding: str
) -> None:
    context = BudgetContext(
        provider="xplor",
        funderSubject=BudgetSubject(
            provider="xplor", subjectType="tenant" if funding == "tenant" else "hq_pool", subjectId=funding
        ),
    )
    monkeypatch.setattr("framework.services.conversation_title_service.get_tenant_id", lambda: "tenant-a")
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
    monkeypatch.setattr(conversation_title_store, "release_refresh", AsyncMock())
    monkeypatch.setattr(conversations, "read_state", _read_state)
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_tenant_llm_service",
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
    monkeypatch.setattr(conversations, "title_service", service)
    tasks: list[asyncio.Task] = []

    def schedule(coro, **_kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(execution, "fire_and_forget", schedule)
    prepared = ChatRunPreparation(
        agent_input="hello",
        capability_query="hello",
        request_context=RuntimeContext(budget_context=context),
        conversation_history=[],
        preloaded_last_response=None,
        should_auto_title=True,
        schedule_memory=False,
        initial_seq=0,
        user_seq=-1,
    )
    now = datetime.now(timezone.utc)
    conversation = ConversationData(
        id="conv_budget_title",
        user_id="title-owner",
        agent_id="agent-a",
        title="New Conversation",
        metadata={},
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    original = tenant_budget_context("tenant-a")
    with budget_context_scope(original):
        if surface == "auto":
            execution._schedule_auto_title_if_needed(
                prepared, conversation=conversation, user_settings={"general": {"titleRegenerationInterval": 5}}
            )
            assert get_current_budget_context() is original
            await asyncio.gather(*tasks)
        else:
            path = ScopePath(
                segments=(
                    ScopeOption(ref=ScopeRef(provider="xplor", scope_type="hq", scope_id="hq-a"), display_name="HQ A"),
                )
            )
            monkeypatch.setattr(budget, "resolve_admin_scope_selection", AsyncMock(return_value=("xplor", path)))
            monkeypatch.setattr(
                ScopedConfigEffectiveService,
                "get_effective_config",
                AsyncMock(
                    return_value=EffectiveScopedConfig(
                        provider="xplor",
                        path=tuple(segment.ref for segment in path.segments),
                        config={},
                        sources=(),
                        resource_bindings=(),
                        effective_resource_bindings=(),
                        resource_binding_sources=(),
                        resource_decisions=(),
                    )
                ),
            )
            resolve = AsyncMock(return_value=context)
            monkeypatch.setattr(extensions.budget_primary_context_provider_registry, "get", lambda: resolve)
            access = AsyncMock()
            monkeypatch.setattr(conversations, "_require_conversation_mutation_access", access)
            principal = authenticated_principal_fixture(user_id="title-owner", tenant_name="tenant-a")
            if funding == "sealed":
                principal = principal.model_copy(
                    update={"token_use": RUNTIME_SESSION_TOKEN_USE, "runtime_budget_context": context}
                )
            request = Request(
                {
                    "type": "http",
                    "headers": []
                    if funding == "sealed"
                    else [
                        (b"x-agentflow-scope-provider", b"xplor"),
                        (b"x-agentflow-scope-type", b"hq"),
                        (b"x-agentflow-scope-id", b"hq-a"),
                    ],
                }
            )
            result = await conversations.generate_conversation_title(
                conversations.ConversationTitleGenerateRequest(seed_message="hello", force=True),
                request,
                conversation_id=conversation.id,
                current_user=principal,
            )
            assert result == {"conversation_id": conversation.id, "title": "Welcome phrase"}
            access.assert_awaited_once_with(conversation.id, principal.user_id, required_access_level="owner")
            if funding == "sealed":
                resolve.assert_not_awaited()
            else:
                resolve.assert_awaited_once()
        assert get_current_budget_context() is original
    assert observed == [canonical_budget_subject_key(context)]
    assert written == ["Welcome phrase"]
