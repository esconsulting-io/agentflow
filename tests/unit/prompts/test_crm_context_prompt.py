from __future__ import annotations

from typing import Any

import pytest

from content_packs.syncly.prompts.dynamic.crm_context.PROMPT import (
    _CRM_CONTEXT_GRAPHQL_MAX_ATTEMPTS,
    _CRM_CONTEXT_GRAPHQL_TIMEOUT_SEC,
    _fetch_crm_user_context_data,
    _render_crm_context_lines,
    render,
)
from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache
from framework.utils.shared_cache import SharedCache
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

_CONNECTED_INTEGRATIONS = {
    "integrations": [{"type": "salesforce", "isConnected": True, "identity": {"userId": "crm-user-1"}}]
}


class _FakeGraphQLClient:
    def __init__(
        self,
        *,
        me_response: dict[str, Any] | None = None,
        me_error: ToolError | None = None,
        fail_operation: str | None = None,
        integrations_response: dict[str, Any] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._me_response = me_response
        self._me_error = me_error
        self._fail_operation = fail_operation
        self._integrations_response = (
            integrations_response if integrations_response is not None else (_CONNECTED_INTEGRATIONS)
        )

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        idempotent: bool,
        bearer_token_override: str | None = None,
        timeout: float = 30.0,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "operation_name": operation_name,
                "idempotent": idempotent,
                "bearer_token_override": bearer_token_override,
                "variables": variables,
                "timeout": timeout,
                "max_attempts": max_attempts,
            }
        )
        if operation_name == self._fail_operation:
            raise RuntimeError(f"{operation_name} failed")
        if operation_name == "MeProfile":
            if self._me_error is not None:
                raise self._me_error
            if self._me_response is not None:
                return self._me_response
            return {
                "me": {
                    "userId": canonical_test_user_id("user-1"),
                    "email": "user@example.com",
                    "title": "AE",
                    "department": "Sales",
                    "managedReps": [{"userId": "user-2"}],
                }
            }
        if operation_name == "Integrations":
            return self._integrations_response
        if operation_name == "GetAllFiscalQuarters":
            return {"getAllFiscalQuarters": [{"uuid": "q1", "year": 2026, "quarter": 1}]}
        if operation_name == "GetOwnedAccounts":
            return {"getOwnedAccounts": [{"id": "acct-1"}, {"id": "acct-2"}]}
        return {}


def _graphql_auth_error() -> ToolError:
    return ToolError(
        "Please sign in again.",
        tool_name="graphql_client",
        details={
            "operation": "MeProfile",
            "errors": [
                {
                    "message": "Please sign in again.",
                    "extensions": {"code": "UNAUTHENTICATED"},
                }
            ],
        },
        is_retryable=False,
        error_type="GRAPHQL_AUTH_ERROR",
    )


def _install_fake_client(monkeypatch: pytest.MonkeyPatch, fake_client: _FakeGraphQLClient) -> None:
    import framework.context.tool_context as tool_context
    import framework.services.graphql_client as graphql_client

    async def get_fake_graphql_client() -> _FakeGraphQLClient:
        return fake_client

    monkeypatch.setattr(tool_context, "get_bearer_token", lambda: "bearer-token")
    monkeypatch.setattr(graphql_client, "get_graphql_client", get_fake_graphql_client)


@pytest.fixture(autouse=True)
def _isolate_core_profile_cache(monkeypatch: pytest.MonkeyPatch):
    import framework.services.core_user_profile as core_user_profile
    import framework.utils.core_account_status as core_account_status

    clear_context()
    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(
        core_user_profile,
        "_core_user_profile_cache",
        SharedCache(cache_name="crm_core_user_profile_test", ttl_sec=60),
    )
    core_user_profile._core_user_profile_inflight.clear()
    monkeypatch.setattr(
        core_account_status,
        "_core_no_account_cache",
        SharedCache(cache_name="crm_core_no_account_test", ttl_sec=60),
    )
    yield
    core_user_profile._core_user_profile_inflight.clear()
    clear_context()


@pytest.mark.asyncio
async def test_crm_context_graphql_reads_are_explicitly_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = _FakeGraphQLClient()
    _install_fake_client(monkeypatch, fake_client)

    data, complete = await _fetch_crm_user_context_data()

    assert data is not None
    assert complete is True
    assert data["crm_user_id"] == "crm-user-1"
    assert data["owned_accounts_count"] == 2
    assert [call["operation_name"] for call in fake_client.calls] == [
        "MeProfile",
        "Integrations",
        "GetAllFiscalQuarters",
        "GetOwnedAccounts",
    ]
    assert all(call["idempotent"] is True for call in fake_client.calls)
    assert all(call["bearer_token_override"] == "bearer-token" for call in fake_client.calls)
    assert all(call["timeout"] == _CRM_CONTEXT_GRAPHQL_TIMEOUT_SEC for call in fake_client.calls)
    assert all(call["max_attempts"] == _CRM_CONTEXT_GRAPHQL_MAX_ATTEMPTS for call in fake_client.calls)


@pytest.mark.asyncio
async def test_crm_context_treats_unprovisioned_core_user_as_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-a"))
    fake_client = _FakeGraphQLClient(me_response={"me": None})
    _install_fake_client(monkeypatch, fake_client)

    assert await _fetch_crm_user_context_data() == (None, True)
    assert await _fetch_crm_user_context_data() == (None, True)

    assert [call["operation_name"] for call in fake_client.calls] == ["MeProfile"]


@pytest.mark.asyncio
async def test_crm_context_reraises_other_graphql_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _graphql_auth_error()
    fake_client = _FakeGraphQLClient(me_error=error)
    _install_fake_client(monkeypatch, fake_client)

    with pytest.raises(ToolError) as exc_info:
        await _fetch_crm_user_context_data()

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_crm_context_reuses_request_preparation_profile_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.execution.request_preparation import _fetch_user_profile

    set_full_context_fixture(bearer_token="bearer-token", tenant_id="tenant-a", user_id="agentflow-user-1")
    fake_client = _FakeGraphQLClient()
    _install_fake_client(monkeypatch, fake_client)

    assert await _fetch_user_profile() == {"title": "AE", "department": "Sales", "is_manager": True}
    data, complete = await _fetch_crm_user_context_data()

    assert data is not None
    assert complete is True
    assert data["owned_accounts_count"] == 2
    assert [call["operation_name"] for call in fake_client.calls] == [
        "MeProfile",
        "Integrations",
        "GetAllFiscalQuarters",
        "GetOwnedAccounts",
    ]


@pytest.mark.asyncio
async def test_crm_context_partial_failure_returns_current_data_without_caching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = _FakeGraphQLClient(fail_operation="GetOwnedAccounts")
    _install_fake_client(monkeypatch, fake_client)

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await render()

    assert "crm_user_id: crm-user-1" in exc_info.value.content
    assert "fiscal_quarters:" in exc_info.value.content
    assert "accounts_owned" not in exc_info.value.content
    assert exc_info.value.reason == "CRM context dependency failure"


@pytest.mark.asyncio
async def test_crm_context_renders_when_a_crm_is_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = _FakeGraphQLClient()
    _install_fake_client(monkeypatch, fake_client)

    content = await render()

    assert "<crm_context>" in content
    assert "crm_user_id: crm-user-1" in content
    assert "accounts_owned: 2" in content


@pytest.mark.asyncio
async def test_crm_context_suppressed_when_no_crm_connected_even_with_other_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = _FakeGraphQLClient(integrations_response={"integrations": []})
    _install_fake_client(monkeypatch, fake_client)

    with pytest.raises(PromptBlockEmpty):
        await render()


def test_crm_context_does_not_repeat_current_user_identity_or_role() -> None:
    lines = _render_crm_context_lines(
        {
            "me": {"title": "AE", "department": "Sales"},
            "owned_accounts_count": 2,
            "is_manager": False,
            "direct_report_ids": [],
            "fiscal_quarters": [],
        }
    )
    rendered = "\n".join(lines)

    assert "accounts_owned: 2" in rendered
    assert "title:" not in rendered
    assert "department:" not in rendered
    assert "rep_hierarchy:" not in rendered
    assert "role:" not in rendered
