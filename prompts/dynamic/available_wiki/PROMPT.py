"""Available wiki block — compact map of user-owned synthesized memory pages."""

from __future__ import annotations

import asyncio
from html import escape

from framework.context.tool_context import get_user_id
from framework.database.base import WikiDirectorySummaryData, WikiPageSummaryData
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache, prompt_block
from framework.prompts.catalog_block import make_tool_scope_key, tools_enabled
from framework.wiki import count_wiki_pages, list_wiki_directory_summaries, list_wiki_page_summaries

MAX_ROOT_PAGES = 12
MAX_ROOT_PAGE_QUERY_ROWS = MAX_ROOT_PAGES + 1
MAX_TOP_LEVEL_DIRECTORIES = 12
MAX_TOP_LEVEL_DIRECTORY_QUERY_ROWS = MAX_TOP_LEVEL_DIRECTORIES + 1

logger = get_logger()


def _attr(value: str) -> str:
    return escape(value, quote=True)


def _render_xml(
    page_count: int,
    pages: list[WikiPageSummaryData],
    directories: list[WikiDirectorySummaryData],
) -> str:
    visible_directories = directories[:MAX_TOP_LEVEL_DIRECTORIES]
    root_page_paths = [page.path for page in pages if "/" not in page.path]
    root_pages = root_page_paths[:MAX_ROOT_PAGES]
    root_pages_truncated = len(root_page_paths) > MAX_ROOT_PAGES
    directories_truncated = len(directories) > MAX_TOP_LEVEL_DIRECTORIES

    lines = ["<available_wiki>"]
    lines.append(f"  <page_count>{page_count}</page_count>")
    if visible_directories:
        lines.append("  <top_level_directories>")
        for directory in visible_directories:
            lines.append(f'    <directory name="{_attr(directory.name)}" pages="{directory.page_count}" />')
        lines.append("  </top_level_directories>")
    else:
        lines.append("  <top_level_directories />")

    if root_pages:
        lines.append("  <root_pages>")
        for path in root_pages:
            lines.append(f'    <page path="{_attr(path)}" />')
        lines.append("  </root_pages>")
    else:
        lines.append("  <root_pages />")

    if root_pages_truncated or directories_truncated:
        lines.append("  <more_available>true</more_available>")
    lines.append("</available_wiki>")
    return "\n".join(lines)


@prompt_block(
    name="available_wiki",
    category="capabilities",
    configurable=True,
    ttl=300,
    agent_cache_scope="shared",
    scope_key=make_tool_scope_key("load_wiki"),
)
async def render() -> str:
    user_id = get_user_id()
    if not user_id:
        raise PromptBlockEmpty()
    if not tools_enabled("load_wiki"):
        raise SkipPromptBlockCache("", reason="load_wiki unavailable")
    try:
        page_count = await count_wiki_pages(user_id)
        if page_count <= 0:
            raise PromptBlockEmpty()
        summaries, directories = await asyncio.gather(
            list_wiki_page_summaries(user_id, limit=MAX_ROOT_PAGE_QUERY_ROWS),
            list_wiki_directory_summaries(user_id, limit=MAX_TOP_LEVEL_DIRECTORY_QUERY_ROWS),
        )
    except Exception as e:  # noqa: BLE001 — prompt rendering should degrade if wiki storage is unavailable
        logger.debug(f"Wiki prompt map skipped for user_id={user_id}: {e}")
        raise PromptBlockEmpty() from e

    return _render_xml(
        page_count,
        summaries,
        directories,
    )
