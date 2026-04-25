"""Regression: ``search_multiple_kbs`` must reject stale website KBs.

The user-facing single-KB and multi-KB endpoints already enforced
``_raise_if_website_requires_refresh``. The agent-scoped catalog search and
the runtime retrieval tool both reach searching via ``search_multiple_kbs``
and used to skip the gate, letting agents return stale results while the UI
told the user to refresh. This test pins the choke-point enforcement.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
import pytest

from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeKB:
    def __init__(self, name: str, *, source_type: str = "file", needs_refresh: bool = False) -> None:
        self.id = f"id-{name}"
        self.name = name
        self.source_type = source_type
        self.source_config: dict[str, Any] = {}
        if source_type == "website":
            self.source_config = {"website": {"needs_refresh": needs_refresh}}
        self._initialized = True
        self.search_calls = 0

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, **_kwargs: Any) -> list[Any]:
        self.search_calls += 1
        return []


@pytest.mark.asyncio
async def test_search_multiple_kbs_raises_when_any_website_kb_is_stale() -> None:
    fresh = _FakeKB("fresh", source_type="file")
    stale = _FakeKB("crawl-me", source_type="website", needs_refresh=True)

    with pytest.raises(HTTPException) as exc_info:
        await search_multiple_kbs(
            knowledge_bases=[fresh, stale],
            params=SearchParams(query="hello", top_k=5),
            limit=5,
        )

    assert exc_info.value.status_code == 409
    assert "crawl-me" in exc_info.value.detail
    # Gate fires BEFORE any search runs — stale results never get fetched.
    assert fresh.search_calls == 0
    assert stale.search_calls == 0


@pytest.mark.asyncio
async def test_search_multiple_kbs_lists_every_stale_website_kb() -> None:
    """Detail must enumerate every stale KB so the UI can prompt for all in one round-trip."""
    stale_a = _FakeKB("alpha", source_type="website", needs_refresh=True)
    stale_b = _FakeKB("beta", source_type="website", needs_refresh=True)
    fresh = _FakeKB("gamma", source_type="website", needs_refresh=False)

    with pytest.raises(HTTPException) as exc_info:
        await search_multiple_kbs(
            knowledge_bases=[stale_a, fresh, stale_b],
            params=SearchParams(query="x", top_k=3),
            limit=3,
        )

    assert exc_info.value.status_code == 409
    assert "alpha" in exc_info.value.detail
    assert "beta" in exc_info.value.detail
    # The non-stale website KB should not be flagged.
    assert "'gamma'" not in exc_info.value.detail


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
