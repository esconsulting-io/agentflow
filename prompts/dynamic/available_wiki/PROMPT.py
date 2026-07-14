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

MAX_ROOT_PAGES = 20
MAX_ROOT_PAGE_QUERY_ROWS = MAX_ROOT_PAGES + 1
MAX_TOP_LEVEL_DIRECTORIES = 40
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
    lines.append(
        "  <guidance>"
        "Wiki pages are durable, synthesized markdown notes organized like a folder tree. This block shows only "
        "root pages and top-level directories. load_wiki follows the same action pattern as load_skill: "
        "action='read' reads a page (home.md when path is omitted), action='list' explores one directory, and "
        "action='search' greps relevant pages. When a list returns has_more=true, call it again with the same path "
        "and limit and pass next_cursor as cursor. Use attachments, search_attachments, and read_file for raw "
        "evidence; citations are optional."
        "</guidance>"
    )
    if visible_directories:
        lines.append(
            f'  <top_level_directories limit="{MAX_TOP_LEVEL_DIRECTORIES}" '
            f'truncated="{str(directories_truncated).lower()}">'
        )
        for directory in visible_directories:
            lines.append(f'    <directory name="{_attr(directory.name)}" pages="{directory.page_count}" />')
        lines.append("  </top_level_directories>")
    else:
        lines.append(f'  <top_level_directories limit="{MAX_TOP_LEVEL_DIRECTORIES}" truncated="false" />')

    if root_pages:
        lines.append(f'  <root_pages limit="{MAX_ROOT_PAGES}" truncated="{str(root_pages_truncated).lower()}">')
        for path in root_pages:
            lines.append(f'    <page path="{_attr(path)}" />')
        lines.append("  </root_pages>")
    else:
        lines.append(f'  <root_pages limit="{MAX_ROOT_PAGES}" truncated="false" />')

    if root_pages_truncated:
        lines.append(
            "  <root_pages_truncation_notice>"
            "Use load_wiki(action='list') to inspect root pages, following next_cursor while has_more is true."
            "</root_pages_truncation_notice>"
        )
    if directories_truncated:
        lines.append(
            "  <directory_truncation_notice>"
            "Use load_wiki(action='list') to inspect the wiki root, following next_cursor while has_more is true."
            "</directory_truncation_notice>"
        )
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
