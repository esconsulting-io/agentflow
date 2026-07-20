from __future__ import annotations

import pytest

from framework.exceptions import ToolError
from tools.internal import field_writer

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_generated_account_field_writer_uses_atomic_graphql_contract(monkeypatch):
    calls = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append((operation_name, query, variables, kwargs))
        return {
            "upsertGeneratedAccountField": {
                "success": True,
                "accountId": "account-id",
                "fieldName": "company_news",
                "generatedAt": "2026-07-20T12:00:00-04:00",
            }
        }

    monkeypatch.setattr(field_writer, "execute_graphql", fake_execute_graphql)

    await field_writer.write_generated_account_field(
        "account-id",
        "company_news",
        '{"summary":"Current"}',
        "2026-07-20T12:00:00-04:00",
        tool_name="company_news",
    )

    assert calls[0][0] == "UpsertGeneratedAccountField"
    assert calls[0][2] == {
        "input": {
            "accountId": "account-id",
            "fieldName": "company_news",
            "value": '{"summary":"Current"}',
            "generatedAt": "2026-07-20T12:00:00-04:00",
        }
    }


async def test_generated_account_field_writer_rejects_incomplete_success_payload(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {"upsertGeneratedAccountField": {"success": True}}

    monkeypatch.setattr(field_writer, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="generated timestamp"):
        await field_writer.write_generated_account_field(
            "account-id",
            "account_summary",
            '{"summary":"Current"}',
            "2026-07-20T16:00:00.000Z",
            tool_name="account_summary",
        )


async def test_generated_account_field_writer_rejects_a_different_account_id(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "upsertGeneratedAccountField": {
                "success": True,
                "accountId": "other-account",
                "fieldName": "account_summary",
                "generatedAt": "2026-07-20T16:00:00.000Z",
            }
        }

    monkeypatch.setattr(field_writer, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="generated timestamp"):
        await field_writer.write_generated_account_field(
            "account-id",
            "account_summary",
            '{"summary":"Current"}',
            "2026-07-20T16:00:00.000Z",
        )
