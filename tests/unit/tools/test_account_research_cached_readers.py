from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

import pytest

from tools.research.account_research import (
    account_recommendations,
    account_summary,
    company_news,
)

ACCOUNT_ID = "acct_123"
ACCOUNT_NAME = "Acme Corp"
NOW = datetime.now(timezone.utc)
FRESH_GENERATED_AT = (NOW - timedelta(hours=1)).isoformat()
STALE_GENERATED_AT = (NOW - timedelta(days=30)).isoformat()


def _json_payload(**overrides: Any) -> str:
    payload = {
        "account_id": ACCOUNT_ID,
        "account_name": ACCOUNT_NAME,
        "company_name": ACCOUNT_NAME,
        "summary": "A useful cached summary.",
        "recommendations": [{"title": "Expand usage"}],
        "sources": [{"title": "Story"}],
        "fresh_sources": [{"title": "Story"}],
        "sec_filings": [{"form": "10-K"}],
        "public_signals": {"jobs": 2},
        "search_query": "Acme Corp news",
        "provider": "multi_source",
        "generated_at": FRESH_GENERATED_AT,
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
        "cached_at": FRESH_GENERATED_AT,
        "cached": True,
    }
    assert calls == [
        (ACCOUNT_ID, "account_summary", "account_summary"),
        (ACCOUNT_ID, "account_summary_generated_at", "account_summary"),
    ]


@pytest.mark.asyncio
async def test_account_summary_cached_reader_misses_stale_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader(
            {
                "account_summary": _json_payload(),
                "account_summary_generated_at": STALE_GENERATED_AT,
            },
            calls,
        ),
    )

    assert await account_summary._read_cached_account_summary(ACCOUNT_ID) is None
    assert calls == [
        (ACCOUNT_ID, "account_summary", "account_summary"),
        (ACCOUNT_ID, "account_summary_generated_at", "account_summary"),
    ]


@pytest.mark.asyncio
async def test_account_summary_cached_reader_misses_missing_account_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader(
            {
                "account_summary": _json_payload(account_id=None),
                "account_summary_generated_at": FRESH_GENERATED_AT,
            },
            calls,
        ),
    )

    assert await account_summary._read_cached_account_summary(ACCOUNT_ID) is None
    assert calls == [(ACCOUNT_ID, "account_summary", "account_summary")]


@pytest.mark.asyncio
async def test_account_summary_cached_reader_misses_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_summary,
        "read_account_field",
        _fake_reader({"account_summary": "{not json"}, calls),
    )

    assert await account_summary._read_cached_account_summary(ACCOUNT_ID) is None
    assert calls == [(ACCOUNT_ID, "account_summary", "account_summary")]


@pytest.mark.asyncio
async def test_account_recommendations_cached_reader_returns_fresh_hit_without_cached_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str | None]] = []
    recommendations = [{"title": "Expand usage"}]
    monkeypatch.setattr(
        account_recommendations,
        "read_account_field",
        _fake_reader(
            {
                "account_recommendations": _json_payload(recommendations=recommendations),
                "account_recommendations_generated_at": FRESH_GENERATED_AT,
            },
            calls,
        ),
    )

    result = await account_recommendations._read_cached_recommendations(ACCOUNT_ID)

    assert result == {
        "account_id": ACCOUNT_ID,
        "account_name": ACCOUNT_NAME,
        "recommendations": recommendations,
        "generated_at": FRESH_GENERATED_AT,
        "cached": True,
    }
    assert "cached_at" not in result
    assert calls == [
        (ACCOUNT_ID, "account_recommendations", "generate_account_recommendations"),
        (ACCOUNT_ID, "account_recommendations_generated_at", "generate_account_recommendations"),
    ]


@pytest.mark.asyncio
async def test_account_recommendations_cached_reader_misses_stale_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_recommendations,
        "read_account_field",
        _fake_reader(
            {
                "account_recommendations": _json_payload(),
                "account_recommendations_generated_at": STALE_GENERATED_AT,
            },
            calls,
        ),
    )

    assert await account_recommendations._read_cached_recommendations(ACCOUNT_ID) is None
    assert calls == [
        (ACCOUNT_ID, "account_recommendations", "generate_account_recommendations"),
        (ACCOUNT_ID, "account_recommendations_generated_at", "generate_account_recommendations"),
    ]


@pytest.mark.asyncio
async def test_account_recommendations_cached_reader_misses_missing_account_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_recommendations,
        "read_account_field",
        _fake_reader(
            {
                "account_recommendations": _json_payload(account_id=None),
                "account_recommendations_generated_at": FRESH_GENERATED_AT,
            },
            calls,
        ),
    )

    assert await account_recommendations._read_cached_recommendations(ACCOUNT_ID) is None
    assert calls == [(ACCOUNT_ID, "account_recommendations", "generate_account_recommendations")]


@pytest.mark.asyncio
async def test_account_recommendations_cached_reader_misses_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        account_recommendations,
        "read_account_field",
        _fake_reader({"account_recommendations": "{not json"}, calls),
    )

    assert await account_recommendations._read_cached_recommendations(ACCOUNT_ID) is None
    assert calls == [(ACCOUNT_ID, "account_recommendations", "generate_account_recommendations")]


@pytest.mark.asyncio
async def test_company_news_cached_reader_returns_fresh_hit_with_fallback_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        company_news,
        "read_account_field",
        _fake_reader(
            {
                "company_news": _json_payload(
                    account_id=None,
                    company_name=None,
                    domain=None,
                    summary=" Cached company news ",
                ),
                "company_news_generated_at": FRESH_GENERATED_AT,
            },
            calls,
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
        "sources": [{"title": "Story"}],
        "fresh_sources": [{"title": "Story"}],
        "sec_filings": [{"form": "10-K"}],
        "public_signals": {"jobs": 2},
        "search_query": "Acme Corp news",
        "provider": "multi_source",
        "generated_at": FRESH_GENERATED_AT,
        "cached_at": FRESH_GENERATED_AT,
        "cached": True,
    }
    assert calls == [
        (ACCOUNT_ID, "company_news", "company_news"),
        (ACCOUNT_ID, "company_news_generated_at", "company_news"),
    ]


@pytest.mark.asyncio
async def test_company_news_cached_reader_misses_stale_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        company_news,
        "read_account_field",
        _fake_reader(
            {
                "company_news": _json_payload(),
                "company_news_generated_at": STALE_GENERATED_AT,
            },
            calls,
        ),
    )

    assert (
        await company_news._read_cached_company_news(
            account_id=ACCOUNT_ID,
            company_name=ACCOUNT_NAME,
            domain=None,
        )
        is None
    )
    assert calls == [
        (ACCOUNT_ID, "company_news", "company_news"),
        (ACCOUNT_ID, "company_news_generated_at", "company_news"),
    ]


@pytest.mark.asyncio
async def test_company_news_cached_reader_misses_missing_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        company_news,
        "read_account_field",
        _fake_reader(
            {
                "company_news": _json_payload(summary=None),
                "company_news_generated_at": FRESH_GENERATED_AT,
            },
            calls,
        ),
    )

    assert (
        await company_news._read_cached_company_news(
            account_id=ACCOUNT_ID,
            company_name=ACCOUNT_NAME,
            domain=None,
        )
        is None
    )
    assert calls == [(ACCOUNT_ID, "company_news", "company_news")]


@pytest.mark.asyncio
async def test_company_news_cached_reader_misses_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        company_news,
        "read_account_field",
        _fake_reader({"company_news": "{not json"}, calls),
    )

    assert (
        await company_news._read_cached_company_news(
            account_id=ACCOUNT_ID,
            company_name=ACCOUNT_NAME,
            domain=None,
        )
        is None
    )
    assert calls == [(ACCOUNT_ID, "company_news", "company_news")]
