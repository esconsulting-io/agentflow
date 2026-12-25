"""Read bounded Wiki summaries for prompt rendering."""

from __future__ import annotations

from agentflow_core.database.base import (
    WikiDirectorySummaryData,
    WikiPageSummaryData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.wiki_store import WikiStore
from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.utils.prompt_read_budget import prompt_database_read


def validate_wiki_list_limit(limit: object) -> int:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return limit


async def list_wiki_page_summaries(
    user_id: str,
    *,
    limit: int,
    partition: PersonalScopePartition,
) -> list[WikiPageSummaryData]:
    """List the first ``limit`` pages, root pages first, then by path."""
    validate_wiki_list_limit(limit)
    db = await get_database()
    async with prompt_database_read(db):
        return await WikiStore(db).list_wiki_page_summaries(
            user_id, limit=limit, scope_partition_key=partition.scope_partition_key
        )


async def list_wiki_directory_summaries(
    user_id: str,
    *,
    limit: int,
    partition: PersonalScopePartition,
) -> list[WikiDirectorySummaryData]:
    validate_wiki_list_limit(limit)
    db = await get_database()
    async with prompt_database_read(db):
        return await WikiStore(db).list_wiki_directory_summaries(
            user_id, limit=limit, scope_partition_key=partition.scope_partition_key
        )
