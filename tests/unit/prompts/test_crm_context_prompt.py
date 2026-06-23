from __future__ import annotations

from typing import Any

import pytest

from framework.context.tool_context import clear_context, set_full_context
from framework.exceptions import ToolError
from framework.utils.shared_cache import SharedCache
from prompts.dynamic.crm_context.PROMPT import _fetch_crm_user_context_data


class _FakeGraphQLClient:
    def __init__(self, *, me_error: ToolError | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._me_error = me_error

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        idempotent: bool,
        bearer_token_override: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "operation_name": operation_name,
                "idempotent": idempotent,
                "bearer_token_override": bearer_token_override,
                "variables": variables,
            }
        )
        if operation_name == "Me":
            if self._me_error is not None:
                raise self._me_error
            return {"me": {"userId": "user-1", "email": "user@example.com", "title": "AE", "department": "Sales"}}
        if operation_name == "Integrations":
            return {"integrations": [{"type": "salesforce", "isConnected": True, "identity": {"userId": "crm-user-1"}}]}
        if operation_name == "GetRepHierarchy":
            return {"getRepHierarchy": {"reps": [], "tree": {"user-1": ["user-2"]}}}
        if operation_name == "GetAllFiscalQuarters":
            return {"getAllFiscalQuarters": [{"uuid": "q1", "year": 2026, "quarter": 1}]}
        if operation_name == "GetOwnedAccounts":
            return {"getOwnedAccounts": [{"id": "acct-1"}, {"id": "acct-2"}]}
        return {}


def _no_account_error() -> ToolError:
    return ToolError(
        "GraphQL error (403): This account is not provisioned for this tenant.",
        tool_name="graphql_client",
        details={
            "operation": "Me",
            "http_status": 403,
            "response": {
                "errors": [
                    {
                        "message": "This account is not provisioned for this tenant.",
                        "extensions": {"code": "NO_ACCOUNT_FOUND"},
                    }
                ],
                "data": {"me": None},
            },
        },
        is_retryable=False,
        error_type="GRAPHQL_HTTP_ERROR",
    )


def _graphql_auth_error() -> ToolError:
    return ToolError(
        "Please sign in again.",
        tool_name="graphql_client",
        details={
            "operation": "Me",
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


@pytest.mark.asyncio
async def test_crm_context_graphql_reads_are_explicitly_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = _FakeGraphQLClient()
    _install_fake_client(monkeypatch, fake_client)

    data = await _fetch_crm_user_context_data()

    assert data is not None
    assert data["crm_user_id"] == "crm-user-1"
    assert data["owned_accounts_count"] == 2
    assert [call["operation_name"] for call in fake_client.calls] == [
        "Me",
        "Integrations",
        "GetRepHierarchy",
        "GetAllFiscalQuarters",
        "GetOwnedAccounts",
    ]
    assert all(call["idempotent"] is True for call in fake_client.calls)
    assert all(call["bearer_token_override"] == "bearer-token" for call in fake_client.calls)


@pytest.mark.asyncio
async def test_crm_context_treats_unprovisioned_core_user_as_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    import framework.utils.core_account_status as core_account_status

    clear_context()
    set_full_context(bearer_token=None, tenant_id="tenant-a", user_id="user-a")
    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(
        core_account_status,
        "_core_no_account_cache",
        SharedCache(cache_name="crm_core_no_account_test", ttl_sec=60),
    )
    fake_client = _FakeGraphQLClient(me_error=_no_account_error())
    _install_fake_client(monkeypatch, fake_client)

    try:
        assert await _fetch_crm_user_context_data() is None
        assert await _fetch_crm_user_context_data() is None
    finally:
        clear_context()

    assert [call["operation_name"] for call in fake_client.calls] == ["Me"]


@pytest.mark.asyncio
async def test_crm_context_reraises_other_graphql_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _graphql_auth_error()
    fake_client = _FakeGraphQLClient(me_error=error)
    _install_fake_client(monkeypatch, fake_client)

    with pytest.raises(ToolError) as exc_info:
        await _fetch_crm_user_context_data()

    assert exc_info.value is error
