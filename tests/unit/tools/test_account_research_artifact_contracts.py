from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from framework.exceptions import ToolError
from framework.services import ServiceRegistry
from framework.tools.result_summarizers import _REGISTRY, ensure_artifact_result_summarizers_initialized
from tools.research.account_research import account_summary, company_news

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ACCOUNT_ID = "cba5b2a3-22e9-40f2-94a2-79628ea0c8c4"
OTHER_ACCOUNT_ID = "2b475be0-1111-4eee-8aaa-111111111111"


def _fresh_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stale_timestamp(days: int = 30) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


async def _last_payload(stream):
    payload = None
    async for item in stream:
        if isinstance(item, dict):
            payload = item
    assert payload is not None
    return payload


async def test_cached_account_summary_emits_companion_generated_at(monkeypatch):
    async def fake_execute_graphql(operation_name, *_args, **_kwargs):
        raise AssertionError(f"cached account summary should not issue any GraphQL ({operation_name})")

    async def fake_read_account_field(account_id, field_name, **_kwargs):
        assert account_id == ACCOUNT_ID
        if field_name == "account_summary":
            return json.dumps(
                {
                    "account_id": ACCOUNT_ID,
                    "account_name": "Acme",
                    "summary": "Acme is healthy.",
                }
            )
        if field_name == "account_summary_generated_at":
            return _fresh_timestamp()
        return None

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(account_summary, "read_account_field", fake_read_account_field)

    result = await _last_payload(account_summary._account_summary_stream(account_id=ACCOUNT_ID, force_refresh=False))

    assert result["generated_at"]
    assert "cached_at" not in result
    assert result["account_name"] == "Acme"
    assert result["summary"] == "Acme is healthy."
    assert "recommendations" not in result


async def test_account_summary_rejects_incomplete_llm_payload(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {"accountSummaryPrompt": {"prompt": "Account context", "accountId": ACCOUNT_ID, "accountName": "Acme"}}

    class FakeLLMService:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"summary": "   "})))]
            )

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: FakeLLMService())

    with pytest.raises(ToolError, match="incomplete account summary"):
        async for _item in account_summary._account_summary_stream(account_id=ACCOUNT_ID, force_refresh=True):
            pass


async def test_account_summary_surfaces_atomic_writeback_failure(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "accountSummaryPrompt": {
                "prompt": "Account context",
                "accountId": ACCOUNT_ID,
                "accountName": "Acme",
            }
        }

    class FakeLLMService:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"summary": "Acme is steady."})))]
            )

    async def fake_write_generated_account_field(*_args, **_kwargs):
        raise ToolError("writeback failed", tool_name="account_summary")

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(account_summary, "write_generated_account_field", fake_write_generated_account_field)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: FakeLLMService())

    with pytest.raises(ToolError, match="writeback failed"):
        await _last_payload(account_summary._account_summary_stream(account_id=ACCOUNT_ID, force_refresh=True))


async def test_account_summary_redacts_llm_errors(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "accountSummaryPrompt": {
                "prompt": "Account context",
                "accountId": ACCOUNT_ID,
                "accountName": "Acme",
            }
        }

    class FakeLLMService:
        async def create_chat_completion(self, **_kwargs):
            raise RuntimeError("provider failed with api_key=super-secret")

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: FakeLLMService())

    with pytest.raises(ToolError) as exc_info:
        async for _item in account_summary._account_summary_stream(account_id=ACCOUNT_ID, force_refresh=True):
            pass

    assert "super-secret" not in str(exc_info.value)
    assert "api_key=[REDACTED]" in str(exc_info.value)


async def test_account_summary_rejects_invalid_returned_account_id(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "accountSummaryPrompt": {"prompt": "Account context", "accountId": f" {ACCOUNT_ID} ", "accountName": "Acme"}
        }

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="account_id must be"):
        async for _item in account_summary._account_summary_stream(account_id=ACCOUNT_ID, force_refresh=True):
            pass


async def test_account_summary_rejects_a_different_returned_account_id(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "accountSummaryPrompt": {"prompt": "Account context", "accountId": OTHER_ACCOUNT_ID, "accountName": "Acme"}
        }

    monkeypatch.setattr(account_summary, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match=f"does not match requested account_id {ACCOUNT_ID}"):
        async for _item in account_summary._account_summary_stream(account_id=ACCOUNT_ID, force_refresh=True):
            pass


async def test_cached_company_news_emits_companion_generated_at(monkeypatch):
    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": variables["accountId"],
                "accountName": "Acme",
                "website": "https://acme.example",
            }
        }

    async def fake_read_account_field(account_id, field_name, **_kwargs):
        assert account_id == ACCOUNT_ID
        if field_name == "company_news":
            return json.dumps(
                {
                    "account_id": ACCOUNT_ID,
                    "company_name": "Acme",
                    "domain": "acme.example",
                    "summary": "Acme announced a rollout.",
                    "entity_match": True,
                    "matched_company_name": "Acme",
                    "matched_domain": "acme.example",
                    "sources": [],
                    "fresh_sources": [],
                    "sec_filings": [],
                    "public_signals": {},
                    "search_query": "Acme news",
                    "provider": "multi_source",
                }
            )
        if field_name == "company_news_generated_at":
            return _fresh_timestamp()
        return None

    monkeypatch.setattr(company_news, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(company_news, "read_account_field", fake_read_account_field)

    result = await _last_payload(company_news._company_news_stream(account_id=ACCOUNT_ID, force_refresh=False))

    assert result["account_id"] == ACCOUNT_ID
    assert result["generated_at"]
    assert "cached_at" not in result


async def test_company_news_rejects_a_different_returned_account_id(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": OTHER_ACCOUNT_ID,
                "accountName": "Acme",
                "website": "https://acme.example",
            }
        }

    monkeypatch.setattr(company_news, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match=f"does not match requested account_id {ACCOUNT_ID}"):
        async for _item in company_news._company_news_stream(account_id=ACCOUNT_ID, force_refresh=True):
            pass


def _summarize_company_news_artifact(payload):
    ensure_artifact_result_summarizers_initialized()
    return _REGISTRY["company_news"].summarizer(payload)


async def test_company_news_artifact_summary_exposes_cache_and_sources():
    generated_at = _fresh_timestamp()
    summary = _summarize_company_news_artifact(
        {
            "account_id": ACCOUNT_ID,
            "company_name": "Acme",
            "summary": "Acme announced a rollout.",
            "generated_at": generated_at,
            "cached": True,
            "sources": [
                {
                    "title": "Acme rollout",
                    "url": "https://news.example/acme-rollout",
                    "published_date": None,
                    "snippet": "Acme announced a rollout.",
                },
                {
                    "title": None,
                    "url": "https://news.example/missing-title",
                    "published_date": "2026-07-04",
                },
                {
                    "title": "Missing URL",
                    "url": None,
                    "published_date": "2026-07-04",
                },
                {
                    "title": "Acme funding",
                    "url": "https://news.example/acme-funding",
                    "published_date": "2026-07-03",
                },
                {
                    "title": "Acme partnership",
                    "url": "https://news.example/acme-partnership",
                    "published_date": "2026-07-02",
                },
                {
                    "title": "Acme extra",
                    "url": "https://news.example/acme-extra",
                    "published_date": "2026-07-01",
                },
            ],
        }
    )

    assert summary["cached"] is True
    assert summary["generated_at"] == generated_at
    assert summary["source_count"] == 6
    assert summary["sources"] == [
        {
            "title": "Acme rollout",
            "url": "https://news.example/acme-rollout",
            "published_date": None,
        },
        {
            "title": "Acme funding",
            "url": "https://news.example/acme-funding",
            "published_date": "2026-07-03",
        },
        {
            "title": "Acme partnership",
            "url": "https://news.example/acme-partnership",
            "published_date": "2026-07-02",
        },
    ]


@pytest.mark.parametrize(
    ("cached_value", "expected"),
    [
        (False, False),
        (None, False),
        ("true", False),
    ],
)
async def test_company_news_artifact_summary_cached_flag_is_strict_bool(cached_value, expected):
    payload = {
        "account_id": ACCOUNT_ID,
        "company_name": "Acme",
        "summary": "Acme announced a rollout.",
        "sources": [],
    }
    if cached_value is not None:
        payload["cached"] = cached_value

    summary = _summarize_company_news_artifact(payload)

    assert summary["cached"] is expected


async def test_company_news_tool_schema_exposes_cache_ttl_and_force_refresh():
    tool_definition = company_news.company_news.get().get_tool_definition()

    assert "Results may be cached up to 1 day" in tool_definition["function"]["description"]
    assert "force_refresh=true" in tool_definition["function"]["description"]
    force_refresh_description = tool_definition["function"]["parameters"]["properties"]["force_refresh"]["description"]
    assert "up to 1 day old" in force_refresh_description
    assert "fresh results" in force_refresh_description


async def test_company_news_stale_cache_regenerates(monkeypatch):
    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": variables["accountId"],
                "accountName": "Acme",
                "website": "https://acme.example",
            }
        }

    async def fake_read_account_field(_account_id, field_name, **_kwargs):
        if field_name == "company_news":
            return json.dumps(
                {
                    "account_id": ACCOUNT_ID,
                    "company_name": "Acme",
                    "domain": "acme.example",
                    "summary": "Old news.",
                    "entity_match": True,
                    "matched_company_name": "Acme",
                    "matched_domain": "acme.example",
                    "sources": [],
                    "fresh_sources": [],
                    "sec_filings": [],
                    "public_signals": {},
                    "search_query": "Acme news",
                    "provider": "multi_source",
                }
            )
        if field_name == "company_news_generated_at":
            return _stale_timestamp()
        return None

    async def fake_fetch_sources(*_args, **_kwargs):
        return {
            "web_search": {"results": []},
            "newsapi": {"success": True, "articles": []},
            "sec": {"success": True, "filings": []},
            "x": {"success": True, "posts": []},
            "reddit": {"success": True, "posts": []},
            "job_postings": {"success": True, "jobs": []},
            "technology_stack": {"success": True, "active_technologies": []},
        }

    class FakeLLMService:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "summary": "Fresh Acme news.",
                                    "entity_match": True,
                                    "matched_company_name": "Acme",
                                    "matched_domain": "acme.example",
                                    "sources": [],
                                }
                            )
                        )
                    )
                ]
            )

    write_calls = []

    async def fake_write_generated_account_field(*args, **_kwargs):
        write_calls.append(args)

    monkeypatch.setattr(company_news, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(company_news, "read_account_field", fake_read_account_field)
    monkeypatch.setattr(company_news, "_fetch_company_news_sources", fake_fetch_sources)
    monkeypatch.setattr(company_news, "write_generated_account_field", fake_write_generated_account_field)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: FakeLLMService())

    result = await _last_payload(company_news._company_news_stream(account_id=ACCOUNT_ID, force_refresh=False))

    assert result["summary"] == "Fresh Acme news."
    assert result.get("cached") is not True
    assert write_calls


async def test_company_news_surfaces_atomic_writeback_failure(monkeypatch):
    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": variables["accountId"],
                "accountName": "Acme",
                "website": None,
            }
        }

    async def fake_fetch_sources(*_args, **_kwargs):
        return {
            "web_search": {"results": []},
            "newsapi": {"success": True, "articles": []},
            "sec": {"success": True, "filings": []},
            "x": {"success": True, "posts": []},
            "reddit": {"success": True, "posts": []},
            "job_postings": {"success": True, "jobs": []},
            "technology_stack": {"success": True, "active_technologies": []},
        }

    class FakeLLMService:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "summary": "Acme announced fresh news.",
                                    "entity_match": True,
                                    "matched_company_name": "Acme",
                                    "matched_domain": None,
                                    "sources": [],
                                }
                            )
                        )
                    )
                ]
            )

    async def fake_write_generated_account_field(*_args, **_kwargs):
        raise ToolError("writeback failed", tool_name="company_news")

    monkeypatch.setattr(company_news, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(company_news, "_fetch_company_news_sources", fake_fetch_sources)
    monkeypatch.setattr(company_news, "write_generated_account_field", fake_write_generated_account_field)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: FakeLLMService())

    with pytest.raises(ToolError, match="writeback failed"):
        await _last_payload(company_news._company_news_stream(account_id=ACCOUNT_ID, force_refresh=True))


async def test_company_news_rejects_blank_or_malformed_synthesis():
    with pytest.raises(ToolError, match="empty company news synthesis"):
        company_news._parse_synthesis_response(" ")

    with pytest.raises(ToolError, match="malformed company news synthesis"):
        company_news._parse_synthesis_response("not json")

    with pytest.raises(ToolError, match="incomplete company news synthesis"):
        company_news._parse_synthesis_response(json.dumps({"summary": " ", "sources": []}))


async def test_company_news_rejects_a_different_synthesized_entity():
    payload = {
        "summary": "News about another Acme.",
        "entity_match": True,
        "matched_company_name": "Acme Holdings",
        "matched_domain": "other-acme.example",
        "sources": [],
    }

    with pytest.raises(ToolError, match="different company name"):
        company_news._parse_synthesis_response(
            json.dumps(payload),
            expected_company_name="Acme",
            expected_domain="acme.example",
        )


async def test_company_news_enforces_no_match_contract():
    payload = {
        "summary": "Unverified coverage about a similarly named entity.",
        "entity_match": False,
        "matched_company_name": None,
        "matched_domain": None,
        "sources": [],
    }

    result = company_news._parse_synthesis_response(
        json.dumps(payload),
        expected_company_name="Acme",
        expected_domain="acme.example",
    )
    assert result == (
        "No recent public information could be verified for Acme without risking a similarly named entity.",
        [],
        False,
        None,
        None,
    )

    payload["sources"] = [{"title": "Wrong Acme"}]
    with pytest.raises(ToolError, match="inconsistent no-match"):
        company_news._parse_synthesis_response(
            json.dumps(payload),
            expected_company_name="Acme",
            expected_domain="acme.example",
        )


async def test_company_news_freshness_merge_never_reintroduces_unselected_sources():
    selected = [
        {
            "title": "Acme launches a new product",
            "url": "https://news.example/acme-launch",
            "snippet": "Acme announced the launch.",
            "published_date": None,
        }
    ]
    fresh = [
        {
            "title": "Acme launch",
            "url": "https://news.example/acme-launch",
            "snippet": "Fresh source text",
            "published_date": "2026-07-20",
        },
        {
            "title": "A similarly named company",
            "url": "https://news.example/wrong-acme",
            "snippet": "Unrelated coverage",
            "published_date": "2026-07-20",
        },
    ]

    assert company_news._merge_sources_with_freshness(selected, fresh) == [
        {
            "title": "Acme launches a new product",
            "url": "https://news.example/acme-launch",
            "snippet": "Acme announced the launch.",
            "published_date": "2026-07-20",
        }
    ]
