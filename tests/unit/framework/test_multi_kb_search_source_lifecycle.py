"""Regression coverage for source lifecycle state in shared multi-KB search."""

from __future__ import annotations

from typing import Any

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
    ) -> None:
        self.id = f"id-{name}"
        self.name = name
        self.source_type = source_type
        self.source_config: dict[str, Any] = {}
        if source_type == "website":
            website_config: dict[str, Any] = {"needs_refresh": needs_refresh}
            if processing_status:
                website_config["processing_status"] = processing_status
            self.source_config = {"website": website_config}
        self._initialized = True
        self.search_calls = 0

    async def search(self, **_kwargs: Any) -> list[Any]:
        self.search_calls += 1
        return []


@pytest.mark.asyncio
async def test_search_multiple_kbs_searches_every_published_kb_independent_of_source_state() -> None:
    file_kb = _FakeKB("docs")
    refresh_requested = _FakeKB("refresh-requested", source_type="website", needs_refresh=True)
    refresh_processing = _FakeKB("refresh-processing", source_type="website", processing_status="processing")
    refresh_failed = _FakeKB("refresh-failed", source_type="website", processing_status="failed")

    result = await search_multiple_kbs(
        knowledge_bases=[file_kb, refresh_requested, refresh_processing, refresh_failed],
        params=SearchParams(query="hello", top_k=5),
        limit=5,
    )

    assert [
        file_kb.search_calls,
        refresh_requested.search_calls,
        refresh_processing.search_calls,
        refresh_failed.search_calls,
    ] == [1, 1, 1, 1]
    assert result["search_metadata"]["knowledge_bases_searched"] == [
        "docs",
        "refresh-requested",
        "refresh-processing",
        "refresh-failed",
    ]
    assert result["search_metadata"]["errors"] == []


@pytest.mark.asyncio
async def test_search_multiple_kbs_ignores_website_shaped_config_on_non_website_sources() -> None:
    file_kb = _FakeKB("docs")
    file_kb.source_config = {"website": {"needs_refresh": True, "processing_status": "failed"}}

    result = await search_multiple_kbs(
        knowledge_bases=[file_kb],
        params=SearchParams(query="anything", top_k=1),
        limit=1,
    )

    assert file_kb.search_calls == 1
    assert result["total_results"] == 0
