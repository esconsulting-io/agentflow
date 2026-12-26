"""Read bounded Wiki summaries for prompt rendering."""

from __future__ import annotations

from agentflow_core.database.base import (
    WikiDirectorySummaryData,
    WikiPageData,
    WikiPageSummaryData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.wiki_store import WikiStore
from agentflow_core.utils.prompt_read_budget import prompt_database_read
from agentflow_core.wiki_spaces import WikiSpace, wiki_storage_owner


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
    partition: WikiSpace,
) -> list[WikiPageSummaryData]:
    """List the first ``limit`` pages, root pages first, then by path."""
    validate_wiki_list_limit(limit)
    db = await get_database()
    owner = wiki_storage_owner(user_id, partition)
    async with prompt_database_read(db):
        return await WikiStore(db).list_wiki_page_summaries(
            owner.owner_user_id,
            limit=limit,
            scope_partition_key=owner.scope_partition_key,
            owner_kind=owner.owner_kind,
        )


async def list_wiki_directory_summaries(
    user_id: str,
    *,
    limit: int,
    partition: WikiSpace,
) -> list[WikiDirectorySummaryData]:
    validate_wiki_list_limit(limit)
    db = await get_database()
    owner = wiki_storage_owner(user_id, partition)
    async with prompt_database_read(db):
        return await WikiStore(db).list_wiki_directory_summaries(
            owner.owner_user_id,
            limit=limit,
            scope_partition_key=owner.scope_partition_key,
            owner_kind=owner.owner_kind,
        )


async def read_wiki_page_for_prompt(user_id: str, path: str, *, partition: WikiSpace) -> WikiPageData | None:
    """Read one page under the prompt read budget, such as the team wiki's index page."""
    db = await get_database()
    owner = wiki_storage_owner(user_id, partition)
    async with prompt_database_read(db):
        return await WikiStore(db).get_wiki_page(
            owner.owner_user_id, path, scope_partition_key=owner.scope_partition_key, owner_kind=owner.owner_kind
        )
