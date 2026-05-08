import json

import pytest

from tools.research.account_research import account_summary, company_news

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _last_payload(stream):
    payload = None
    async for item in stream:
        if isinstance(item, dict):
            payload = item
    assert payload is not None
    return payload


async def test_cached_account_summary_emits_cached_at_alias(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "accountSummaryPrompt": {
                "prompt": "Summarize Acme.",
                "accountName": "Acme",
            }
        }

    async def fake_read_account_field(_account_id, field_name, **_kwargs):
        if field_name == "account_summary":
            return json.dumps({"summary": "Acme is healthy.", "recommendations": []})
        if field_name == "account_summary_generated_at":
            return "2026-04-27T14:00:00+00:00"
        return None

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(account_summary, "read_account_field", fake_read_account_field)

    result = await _last_payload(account_summary._account_summary_stream(account_id="acct-1", force_refresh=False))

    assert result["generated_at"] == "2026-04-27T14:00:00+00:00"
    assert result["cached_at"] == "2026-04-27T14:00:00+00:00"


async def test_cached_company_news_emits_cached_at_alias(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountName": "Acme",
                "website": "https://acme.example",
            }
        }

    async def fake_read_account_field(_account_id, field_name, **_kwargs):
        if field_name == "company_news":
            return json.dumps({"summary": "Acme announced a rollout.", "sources": []})
        if field_name == "company_news_generated_at":
            return "2026-04-27T14:00:00+00:00"
        return None

    monkeypatch.setattr(company_news, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(company_news, "read_account_field", fake_read_account_field)

    result = await _last_payload(company_news._company_news_stream(account_id="acct-1", force_refresh=False))

    assert result["generated_at"] == "2026-04-27T14:00:00+00:00"
    assert result["cached_at"] == "2026-04-27T14:00:00+00:00"
