"""A search over no knowledge bases returns nothing and never builds a ranking statement."""

from __future__ import annotations

import pytest

from framework.knowledge.multi_kb_search import search_knowledge_bases
from framework.knowledge.search_models import SearchParams
from framework.knowledge.vectordb.pgvector_db import search_chunks

pytestmark = [pytest.mark.unit]


@pytest.mark.asyncio
async def test_searching_no_knowledge_bases_returns_no_documents() -> None:
    search = await search_knowledge_bases([], SearchParams(query="anything", enable_query_rewrite=True), limit=5)

    assert (search.documents, search.searched, search.errors, search.truncated) == ([], [], [], False)


@pytest.mark.asyncio
async def test_the_ranking_statement_refuses_an_empty_target_list() -> None:
    with pytest.raises(ValueError, match="at least one target"):
        await search_chunks(
            [], queries=["anything"], search_type="hybrid", alpha=0.5, limit=5, threshold=0.0, metadata_filters=None
        )
