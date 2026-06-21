from __future__ import annotations

from typing import Any

import pytest

from prompts.dynamic.crm_context.PROMPT import _fetch_crm_user_context_data


class _FakeGraphQLClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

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


@pytest.mark.asyncio
async def test_crm_context_graphql_reads_are_explicitly_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import framework.context.tool_context as tool_context
    import framework.services.graphql_client as graphql_client

    fake_client = _FakeGraphQLClient()

    async def get_fake_graphql_client() -> _FakeGraphQLClient:
        return fake_client

    monkeypatch.setattr(tool_context, "get_bearer_token", lambda: "bearer-token")
    monkeypatch.setattr(graphql_client, "get_graphql_client", get_fake_graphql_client)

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
