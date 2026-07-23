"""Regression coverage for website state in shared multi-KB search."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
import pytest

from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeKB:
    def __init__(
        self,
        name: str,
        *,
        source_type: str = "file",
        needs_refresh: bool = False,
        processing_status: str | None = None,
        processing_error: str | None = None,
    ) -> None:
        self.id = f"id-{name}"
        self.name = name
        self.source_type = source_type
        self.source_config: dict[str, Any] = {}
        if source_type == "website":
            website_config: dict[str, Any] = {"needs_refresh": needs_refresh}
            if processing_status:
                website_config["processing_status"] = processing_status
            if processing_error:
                website_config["processing_error"] = processing_error
            self.source_config = {"website": website_config}
        self._initialized = True
        self.search_calls = 0

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, **_kwargs: Any) -> list[Any]:
        self.search_calls += 1
        return []


@pytest.mark.asyncio
async def test_search_multiple_kbs_searches_last_published_website_index_when_refresh_is_needed() -> None:
    fresh = _FakeKB("fresh", source_type="file")
    stale = _FakeKB("crawl-me", source_type="website", needs_refresh=True)

    result = await search_multiple_kbs(
        knowledge_bases=[fresh, stale],
        params=SearchParams(query="hello", top_k=5),
        limit=5,
    )

    assert fresh.search_calls == 1
    assert stale.search_calls == 1
    assert result["search_metadata"]["errors"] == []


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_search_multiple_kbs_reports_blocked_websites_and_searches_healthy_kbs() -> None:
    queued = _FakeKB("queued-site", source_type="website", processing_status="queued")
    failed = _FakeKB(
        "failed-site",
        source_type="website",
        processing_status="failed",
        processing_error="crawl timed out",
    )
    healthy = _FakeKB("healthy-docs")

    result = await search_multiple_kbs(
        knowledge_bases=[queued, healthy, failed],
        params=SearchParams(query="x", top_k=3),
        limit=3,
    )

    assert queued.search_calls == 0
    assert failed.search_calls == 0
    assert healthy.search_calls == 1
    assert result["search_metadata"]["knowledge_bases_searched"] == ["healthy-docs"]
    assert result["search_metadata"]["errors"] == [
        {
            "kb_id": "id-queued-site",
            "kb_name": "queued-site",
            "error": "WebsiteSearchBlocked",
            "message": "Website knowledge base 'queued-site' is still processing and cannot be searched yet",
        },
        {
            "kb_id": "id-failed-site",
            "kb_name": "failed-site",
            "error": "WebsiteSearchBlocked",
            "message": "Website knowledge base 'failed-site' failed to process: crawl timed out",
        },
    ]


@pytest.mark.asyncio
async def test_search_multiple_kbs_raises_when_every_website_is_blocked() -> None:
    queued = _FakeKB("queued-site", source_type="website", processing_status="queued")
    failed = _FakeKB("failed-site", source_type="website", processing_status="failed")

    with pytest.raises(HTTPException) as exc_info:
        await search_multiple_kbs(
            knowledge_bases=[queued, failed],
            params=SearchParams(query="x", top_k=3),
            limit=3,
        )

    assert exc_info.value.status_code == 409
    assert "queued-site" in exc_info.value.detail
    assert "failed-site" in exc_info.value.detail
    assert queued.search_calls == 0
    assert failed.search_calls == 0


@pytest.mark.asyncio
async def test_search_multiple_kbs_compacts_failed_processing_errors() -> None:
    failed = _FakeKB(
        "failed-site",
        source_type="website",
        processing_status="failed",
        processing_error=("crawl\n" + ("timed out " * 80)),
    )

    with pytest.raises(HTTPException) as exc_info:
        await search_multiple_kbs(
            knowledge_bases=[failed],
            params=SearchParams(query="x", top_k=3),
            limit=3,
        )

    assert exc_info.value.status_code == 409
    assert "\n" not in exc_info.value.detail
    assert exc_info.value.detail.endswith("...")
    assert len(exc_info.value.detail) < 340


@pytest.mark.asyncio
async def test_search_multiple_kbs_allows_fresh_website_kbs() -> None:
    fresh_website = _FakeKB("fresh-site", source_type="website", needs_refresh=False)
    file_kb = _FakeKB("docs", source_type="file")

    result = await search_multiple_kbs(
        knowledge_bases=[fresh_website, file_kb],
        params=SearchParams(query="anything", top_k=2),
        limit=2,
    )

    # Both KBs should have been searched.
    assert fresh_website.search_calls == 1
    assert file_kb.search_calls == 1
    assert result["search_metadata"]["limit"] == 2


@pytest.mark.asyncio
async def test_search_multiple_kbs_ignores_needs_refresh_on_non_website_kbs() -> None:
    """``needs_refresh`` only applies to website KBs — the gate must not trip
    on a file-type KB that happens to carry the flag in stray config."""
    file_kb = _FakeKB("docs", source_type="file")
    file_kb.source_config = {"website": {"needs_refresh": True}}  # stray data; should be ignored

    result = await search_multiple_kbs(
        knowledge_bases=[file_kb],
        params=SearchParams(query="anything", top_k=1),
        limit=1,
    )

    assert file_kb.search_calls == 1
    assert result["total_results"] == 0
