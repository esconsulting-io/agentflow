"""Regression: multi_kb_search.search_multiple_kbs must call kb.search()
with the supported (query, params) kwargs only.

A previous revision passed an unsupported ``timeout_seconds`` kwarg. The
broad per-KB exception handler swallowed the resulting ``TypeError`` and
every multi-KB search silently returned zero results.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.unit]


class _FakeKB:
    def __init__(self, name: str = "fake-kb") -> None:
        self.id = "kb_1"
        self.name = name
        self._initialized = True
        self.search_calls: list[dict[str, Any]] = []

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, **kwargs: Any) -> list[Any]:
        self.search_calls.append(kwargs)
        return []


@pytest.mark.asyncio
async def test_kb_search_called_without_timeout_kwarg() -> None:
    kb = _FakeKB()
    params = SearchParams(query="hello", top_k=5)

    await search_multiple_kbs(knowledge_bases=[kb], params=params, limit=5)

    assert len(kb.search_calls) == 1
    call = kb.search_calls[0]
    # Only the documented kwargs should reach kb.search; an unexpected
    # ``timeout_seconds`` here would TypeError and the broad except in
    # search_multiple_kbs would silently mask it as a per-KB failure.
    assert set(call) <= {"query", "params"}
    assert call["query"] == "hello"
