import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.knowledge_bases import authorization, search
from agentflow_core.app.schemas.knowledge_bases import KBSearchRequest, MultiKBSearchRequest
from agentflow_core.budget import contributions as extensions
from agentflow_core.budget.identity import canonical_budget_subject_key
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE
from agentflow_core.knowledge.search_contract import build_search_contract_metadata
from agentflow_core.knowledge_errors import SearchError
from agentflow_core.plugins.budget_context import (
    BudgetContext,
    BudgetSubject,
    budget_context_scope,
    get_current_budget_context,
)
from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture

_SCOPE_HEADERS = [
    (b"x-agentflow-scope-provider", b"fabrikam"),
    (b"x-agentflow-scope-type", b"product"),
    (b"x-agentflow-scope-id", b"product-a"),
]


@pytest.fixture
def budget_contributions() -> Iterator[extensions.BudgetContributionState]:
    """The registered budget contributions, restored after the test replaces them."""
    snapshot = extensions.snapshot_budget_contributions()
    try:
        yield snapshot
    finally:
        extensions.restore_budget_contributions(snapshot)


@pytest.mark.parametrize("kb_count", [1, 3])
@pytest.mark.parametrize("funding", ["tenant", "hq_pool", "sealed"])
async def test_search_provider_uses_verified_funder_not_generic_authentication(
    monkeypatch: pytest.MonkeyPatch,
    budget_contributions: extensions.BudgetContributionState,
    kb_count: int,
    funding: str,
) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-a")
    path = ScopePath(segments=(ScopeOption(ref=product, display_name="Product A"),))
    selected = AsyncMock(return_value=("fabrikam", path))
    monkeypatch.setattr(authorization, "resolve_admin_scope_selection", selected)
    context = BudgetContext(
        provider="fabrikam",
        funderSubject=BudgetSubject(
            provider="fabrikam", subjectType="tenant" if funding == "tenant" else "hq_pool", subjectId=funding
        ),
        policyTemplateId="fabrikam-unscoped-tenant",
        enabledGuardrailKinds=(),
    )
    resolve = AsyncMock(return_value=context)
    extensions.restore_budget_contributions(replace(budget_contributions, primary_context_provider=resolve))
    principal = authenticated_principal_fixture(user_id="search-owner", tenant_name="tenant-a")
    if funding == "sealed":
        principal = principal.model_copy(
            update={"token_use": RUNTIME_SESSION_TOKEN_USE, "runtime_budget_context": context}
        )
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": _SCOPE_HEADERS})
    observed: list[str] = []

    async def provider_search(**_kwargs):
        # The embedder/LLM usage context captures this same ambient funding snapshot.
        from agentflow_core.context.usage import LLMUsageContext

        provider_context = LLMUsageContext().budget_context
        assert provider_context is not None
        observed.append(canonical_budget_subject_key(provider_context))
        return []

    kb_ids = [uuid.uuid4() for _ in range(kb_count)]
    records = [SimpleNamespace(id=kb_id) for kb_id in kb_ids]

    class _Session:
        async def execute(self, _statement, _params):
            return SimpleNamespace(scalars=lambda: records)

    @asynccontextmanager
    async def session():
        yield _Session()

    async def fused_search(*, knowledge_bases, **_kwargs):
        await asyncio.gather(*(kb.search() for kb in knowledge_bases))
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": build_search_contract_metadata(
                query="welcome", search_type="hybrid", limit=10, similarity_threshold=None, knowledge_bases_searched=[]
            ),
        }

    monkeypatch.setattr(
        search,
        "knowledge_base_catalog_access",
        AsyncMock(return_value=SimpleNamespace(sql="", params={}, search_availability_sql="", is_tenant_admin=False)),
    )
    monkeypatch.setattr(search, "get_async_session", session)
    monkeypatch.setattr(
        search, "resolve_knowledge_base_record", AsyncMock(return_value=SimpleNamespace(search=provider_search))
    )
    monkeypatch.setattr(search, "search_multiple_kbs", fused_search)
    original = tenant_budget_context("tenant-a")
    with budget_context_scope(original):
        result = await search.search_multiple_knowledge_bases(
            request, MultiKBSearchRequest(query="welcome", kb_ids=kb_ids), current_user=principal
        )
        assert get_current_budget_context() is original
    assert result.total_results == 0
    assert observed == [canonical_budget_subject_key(context)] * kb_count
    if funding == "sealed":
        selected.assert_not_awaited()
        resolve.assert_not_awaited()
    else:
        selected.assert_awaited_once()
        resolve.assert_awaited_once()


async def test_search_scope_rejection_prevents_provider_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        authorization, "resolve_admin_scope_selection", AsyncMock(side_effect=HTTPException(403, "Scope denied"))
    )
    load = AsyncMock()
    monkeypatch.setattr(search, "get_authorized_kb_from_database", load)
    with pytest.raises(HTTPException) as error:
        await search.search_knowledge_base(
            Request({"type": "http", "headers": _SCOPE_HEADERS}),
            KBSearchRequest(query="welcome"),
            knowledge_base_id="kb-a",
            current_user=authenticated_principal_fixture(user_id="search-owner", tenant_name="tenant-a"),
        )
    assert error.value.status_code == 403
    assert error.value.detail == "Scope denied"
    load.assert_not_awaited()


async def test_failed_search_restores_callers_budget_context(monkeypatch: pytest.MonkeyPatch) -> None:
    context = BudgetContext(
        provider="fabrikam", funderSubject=BudgetSubject(provider="fabrikam", subjectType="hq_pool", subjectId="hq-a")
    )
    principal = authenticated_principal_fixture(
        user_id="search-owner",
        tenant_name="tenant-a",
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_budget_context=context,
    )

    async def provider_search(*_args, **_kwargs):
        assert get_current_budget_context() is context
        raise SearchError("Provider unavailable")

    monkeypatch.setattr(search, "get_authorized_kb_from_database", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(search, "search_knowledge_bases", provider_search)
    original = tenant_budget_context("tenant-a")
    with budget_context_scope(original):
        with pytest.raises(ApiError) as error:
            await search.search_knowledge_base(
                Request({"type": "http", "headers": []}),
                KBSearchRequest(query="welcome"),
                knowledge_base_id="kb-a",
                current_user=principal,
            )
        assert get_current_budget_context() is original
    assert error.value.status_code == 500
    assert error.value.code == "knowledge_base_search_failed"
    assert error.value.message == "Provider unavailable"
