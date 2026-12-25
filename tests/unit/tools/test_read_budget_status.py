from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.budget.status import ContextBudgetStatus
from agentflow_core.bundled.tools.settings import read_budget_status as read_budget_status_module
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_sessions import RuntimeSessionReplayError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.principal_ref import PrincipalRef

pytestmark = [pytest.mark.asyncio]


def _principal(context=None) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=PrincipalRef(provider="test", issuer="https://issuer.example", subject="runtime-user", kind="human"),
        tenant_name="tenant-a",
        token_use="runtime_session",
        token_claims={
            "snapshot_id": "ac33ed18-d9ca-4e5f-a369-ed455480af20",
            "session_family": "b2398414-bf7e-46bc-971f-21b1bb2343b1",
            "generation": 2,
            "context_digest": "a" * 64,
        },
        runtime_budget_context=context or tenant_budget_context("tenant-a"),
    )


def _runtime(context=None):
    return build_tool_runtime_context(
        call_id="budget-status-call",
        tenant_id="tenant-a",
        user_id=_principal().user_id,
        request_context=RuntimeContext(
            memory_enabled=True, budget_context=context or tenant_budget_context("tenant-a")
        ),
    )


class _Database:
    @asynccontextmanager
    async def async_session_factory(self):
        yield object()


async def test_read_budget_status_revalidates_generation_and_returns_only_coarse_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = tenant_budget_context("tenant-a")
    principal = _principal(context)
    revalidate = AsyncMock()
    inputs = object()
    load_inputs = AsyncMock(return_value=inputs)
    read_status = AsyncMock(
        return_value=ContextBudgetStatus(
            state="near_exhaustion",
            category="monthly_llm_budget",
            period_start="2026-08-01",
            policy=SimpleNamespace(),
            effective_cap_usd=Decimal("100"),
            effective_source={"kind": "policy_template"},
            settled_usd=Decimal("70"),
            reserved_usd=Decimal("10"),
        )
    )
    monkeypatch.setattr(read_budget_status_module, "get_auth_principal", lambda: principal)
    monkeypatch.setattr(read_budget_status_module, "get_database", AsyncMock(return_value=_Database()))
    monkeypatch.setattr(read_budget_status_module, "revalidate_runtime_principal_in_session", revalidate)
    monkeypatch.setattr(read_budget_status_module, "load_budget_status_inputs_in_session", load_inputs)
    monkeypatch.setattr(read_budget_status_module, "read_context_budget_status", read_status)

    result = await read_budget_status_module.read_budget_status(runtime=_runtime(context))
    assert result.model_dump() == {
        "state": "near_exhaustion",
        "category": "monthly_llm_budget",
        "period_start": "2026-08-01",
    }
    revalidate.assert_awaited_once()
    load_inputs.assert_awaited_once()
    read_status.assert_awaited_once_with(inputs)


async def test_read_budget_status_rejects_missing_or_mismatched_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_budget_status_module, "get_auth_principal", lambda: None)
    with pytest.raises(ToolError, match="authenticated runtime context"):
        await read_budget_status_module.read_budget_status(runtime=_runtime())

    principal = _principal(tenant_budget_context("tenant-a"))
    monkeypatch.setattr(read_budget_status_module, "get_auth_principal", lambda: principal)
    with pytest.raises(ToolError, match="stale or invalid"):
        await read_budget_status_module.read_budget_status(runtime=_runtime(tenant_budget_context("tenant-b")))


async def test_read_budget_status_fails_closed_on_stale_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_budget_status_module, "get_auth_principal", _principal)
    monkeypatch.setattr(read_budget_status_module, "get_database", AsyncMock(return_value=_Database()))
    monkeypatch.setattr(
        read_budget_status_module,
        "revalidate_runtime_principal_in_session",
        AsyncMock(side_effect=RuntimeSessionReplayError("stale")),
    )
    with pytest.raises(ToolError, match="stale or invalid"):
        await read_budget_status_module.read_budget_status(runtime=_runtime())


async def test_read_budget_status_tool_has_no_subject_or_detail_argument() -> None:
    registered = read_budget_status_module.read_budget_status.get()
    assert registered.auth == "user"
    assert registered.approval_config is None
    assert registered.cache == "never"
    assert registered.input_schema_openai["properties"] == {}


async def test_read_budget_status_reports_unavailable_authority_as_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_budget_status_module, "get_auth_principal", _principal)
    monkeypatch.setattr(read_budget_status_module, "get_database", AsyncMock(return_value=_Database()))
    monkeypatch.setattr(read_budget_status_module, "revalidate_runtime_principal_in_session", AsyncMock())
    monkeypatch.setattr(
        read_budget_status_module,
        "load_budget_status_inputs_in_session",
        AsyncMock(side_effect=AuthorityUnavailable("recovering")),
    )
    with pytest.raises(ToolError, match="temporarily unavailable"):
        await read_budget_status_module.read_budget_status(runtime=_runtime())
