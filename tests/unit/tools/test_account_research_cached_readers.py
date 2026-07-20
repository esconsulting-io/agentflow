from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

import pytest

from framework.exceptions import ToolError
from tools.research.account_research import account_recommendations, account_summary, company_news

ACCOUNT_ID = "cba5b2a3-22e9-40f2-94a2-79628ea0c8c4"
ACCOUNT_NAME = "Acme Corp"
FRESH_GENERATED_AT = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
STALE_GENERATED_AT = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()


def _json_payload(**overrides: Any) -> str:
    payload = {
        "account_id": ACCOUNT_ID,
        "account_name": ACCOUNT_NAME,
        "company_name": ACCOUNT_NAME,
        "domain": None,
        "summary": "A useful cached summary.",
        "entity_match": True,
        "matched_company_name": ACCOUNT_NAME,
        "matched_domain": None,
        "recommendations": [{"title": "Expand usage"}],
        "sources": [
            {
                "title": "Story",
                "url": "https://news.example/story",
                "snippet": "Acme announced an update.",
                "published_date": "2026-07-20",
            }
        ],
        "fresh_sources": [{"title": "Story"}],
        "sec_filings": [{"form": "10-K"}],
        "public_signals": {"jobs": 2},
        "search_query": "Acme Corp news",
        "provider": "multi_source",
    }
    payload.update(overrides)
    return json.dumps(payload)


def _fake_reader(values: dict[str, str | None], calls: list[tuple[str, str, str | None]]):
    async def read_account_field(account_id: str, field: str, *, tool_name: str | None = None) -> str | None:
        calls.append((account_id, field, tool_name))
        return values.get(field)

    return read_account_field


@pytest.mark.asyncio
async def test_account_summary_cached_reader_returns_fresh_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader(
            {
                "account_summary": _json_payload(summary=" Account summary "),
                "account_summary_generated_at": FRESH_GENERATED_AT,
            },
            calls,
        ),
    )

    result = await account_summary._read_cached_account_summary(ACCOUNT_ID)

    assert result == {
        "account_id": ACCOUNT_ID,
        "account_name": ACCOUNT_NAME,
        "summary": " Account summary ",
        "generated_at": FRESH_GENERATED_AT,
        "cached": True,
    }
    assert calls == [
        (ACCOUNT_ID, "account_summary", "account_summary"),
        (ACCOUNT_ID, "account_summary_generated_at", "account_summary"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generated_at", "error"),
    [
        (None, "requires companion field"),
        ("2026-07-20T12:00:00", "not a valid timestamp"),
    ],
)
async def test_account_summary_cached_reader_surfaces_an_invalid_companion_timestamp(
    monkeypatch: pytest.MonkeyPatch,
    generated_at: str | None,
    error: str,
) -> None:
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader(
            {
                "account_summary": _json_payload(generated_at=FRESH_GENERATED_AT),
                "account_summary_generated_at": generated_at,
            },
            [],
        ),
    )

    with pytest.raises(ToolError, match=error):
        await account_summary._read_cached_account_summary(ACCOUNT_ID)


@pytest.mark.asyncio
async def test_account_summary_cached_reader_misses_when_the_cache_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader(
            {
                "account_summary": _json_payload(),
                "account_summary_generated_at": STALE_GENERATED_AT,
            },
            [],
        ),
    )

    assert await account_summary._read_cached_account_summary(ACCOUNT_ID) is None


@pytest.mark.asyncio
async def test_account_summary_cached_reader_surfaces_invalid_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader({"account_summary": "{not json"}, []),
    )

    with pytest.raises(ToolError, match="not valid JSON"):
        await account_summary._read_cached_account_summary(ACCOUNT_ID)


@pytest.mark.asyncio
async def test_account_recommendations_cached_reader_returns_fresh_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    recommendations = [{"title": "Expand usage"}]
    monkeypatch.setattr(
        account_recommendations,
        "read_account_field",
        _fake_reader(
            {
                "account_recommendations": _json_payload(recommendations=recommendations),
                "account_recommendations_generated_at": FRESH_GENERATED_AT,
            },
            [],
        ),
    )

    assert await account_recommendations._read_cached_recommendations(ACCOUNT_ID) == {
        "account_id": ACCOUNT_ID,
        "account_name": ACCOUNT_NAME,
        "recommendations": recommendations,
        "generated_at": FRESH_GENERATED_AT,
        "cached": True,
    }


@pytest.mark.asyncio
async def test_company_news_cached_reader_returns_fresh_exact_entity_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        company_news,
        "read_account_field",
        _fake_reader(
            {
                "company_news": _json_payload(
                    domain="acme.example",
                    matched_domain="acme.example",
                    summary="Cached company news",
                ),
                "company_news_generated_at": FRESH_GENERATED_AT,
            },
            [],
        ),
    )

    result = await company_news._read_cached_company_news(
        account_id=ACCOUNT_ID,
        company_name=ACCOUNT_NAME,
        domain="acme.example",
    )

    assert result == {
        "account_id": ACCOUNT_ID,
        "company_name": ACCOUNT_NAME,
        "domain": "acme.example",
        "summary": "Cached company news",
        "entity_match": True,
        "matched_company_name": ACCOUNT_NAME,
        "matched_domain": "acme.example",
        "sources": [
            {
                "title": "Story",
                "url": "https://news.example/story",
                "snippet": "Acme announced an update.",
                "published_date": "2026-07-20",
            }
        ],
        "fresh_sources": [{"title": "Story"}],
        "sec_filings": [{"form": "10-K"}],
        "public_signals": {"jobs": 2},
        "search_query": "Acme Corp news",
        "provider": "multi_source",
        "generated_at": FRESH_GENERATED_AT,
        "cached": True,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"company_name": "Other Acme"},
        {"domain": "other.example"},
        {"summary": None},
    ],
)
@pytest.mark.asyncio
async def test_company_news_cached_reader_surfaces_a_different_entity_or_shape(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        company_news,
        "read_account_field",
        _fake_reader({"company_news": _json_payload(**overrides)}, []),
    )

    with pytest.raises(ToolError, match="invalid payload"):
        await company_news._read_cached_company_news(
            account_id=ACCOUNT_ID,
            company_name=ACCOUNT_NAME,
            domain=None,
        )
