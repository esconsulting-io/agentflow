"""Fixture-backed GraphQL stand-ins for live external tools during eval."""

from __future__ import annotations

from typing import Any

from framework.context.tool_context import get_conversation_id
from framework.evals.context import active_fixture_set, active_live_external_tool
from framework.evals.dispatcher import get_fixture_account_snapshot
from framework.evals.fixture_accounts import fixture_account_key_to_uuid
from framework.exceptions import ToolError

_COMPANY_NEWS_GRAPHQL_OPERATIONS = frozenset(
    {
        "GetAccountResearchContext",
        "FieldByName",
        "GetFieldObjectValue",
        "UpsertGeneratedAccountField",
    }
)


async def maybe_serve_fixture_graphql_for_live_tool(
    operation_name: str,
    variables: dict[str, Any] | None,
    *,
    tool_name: str,
) -> dict[str, Any] | None:
    """Return fixture GraphQL data for company_news during fixture-backed eval."""
    fixture_set = active_fixture_set()
    if fixture_set is None or active_live_external_tool() != "company_news":
        return None
    if operation_name not in _COMPANY_NEWS_GRAPHQL_OPERATIONS:
        return None

    if operation_name == "GetAccountResearchContext":
        return await _serve_company_news_account_context(
            fixture_set=fixture_set,
            variables=variables or {},
            tool_name=tool_name,
        )
    if operation_name == "FieldByName":
        return {"fieldByName": None}
    if operation_name == "GetFieldObjectValue":
        return {"getFieldObjectValue": None}
    if operation_name == "UpsertGeneratedAccountField":
        return _serve_company_news_writeback(variables or {})
    return None


async def _serve_company_news_account_context(
    *,
    fixture_set: str,
    variables: dict[str, Any],
    tool_name: str,
) -> dict[str, Any]:
    account_id = variables.get("accountId")
    if not isinstance(account_id, str) or not account_id.strip():
        raise ToolError(
            "accountId is required for GetAccountResearchContext.",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    account_id = account_id.strip()
    conversation_id = get_conversation_id()
    if not conversation_id:
        raise ToolError(
            "Fixture-backed company_news requires an active conversation id.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_CONTEXT_INVALID",
        )

    account = await get_fixture_account_snapshot(
        fixture_set=fixture_set,
        conversation_id=conversation_id,
        account_id=account_id,
    )
    if account is None:
        return {"synclyAccount": None}

    account_key = account.get("_fixture_account_key")
    if not isinstance(account_key, str):
        raise ToolError(
            f"Could not resolve fixture account key for account {account_id}.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    company_name = account.get("name")
    if not isinstance(company_name, str) or not company_name.strip():
        raise ToolError(
            f"Could not resolve company name for fixture account {account_id}.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    website = account.get("website")
    if website is not None and not isinstance(website, str):
        raise ToolError(
            f"Fixture account website for {account_id} had an invalid shape.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )

    return {
        "synclyAccount": {
            "accountId": fixture_account_key_to_uuid(account_key),
            "accountName": company_name.strip(),
            "website": website,
        }
    }


def _serve_company_news_writeback(variables: dict[str, Any]) -> dict[str, Any]:
    payload = variables.get("input")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "upsertGeneratedAccountField": {
            "success": True,
            "accountId": payload.get("accountId"),
            "fieldName": payload.get("fieldName"),
            "generatedAt": payload.get("generatedAt"),
        }
    }


__all__ = ["maybe_serve_fixture_graphql_for_live_tool"]
