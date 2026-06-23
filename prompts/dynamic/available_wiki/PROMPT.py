"""Available wiki block — compact map of user-owned synthesized memory pages."""

from __future__ import annotations

import asyncio
from html import escape

from framework.context.tool_context import get_user_id
from framework.database.base import WikiDirectorySummaryData, WikiPageSummaryData
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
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
        "action='search' greps relevant pages. Use attachments, search_attachments, and read_file for raw evidence; "
        "citations are optional."
        "</guidance>"
    )
    lines.append(
        "  <maintenance_policy>"
        "Use the Wiki as a Confluence-style notebook for longer-term project notes, decisions, procedures, policies, "
        "reference guides, research summaries, and reusable context. Do not use it for short-lived task state, small "
        "atomic facts or preferences that belong in Core/Archival memory, or raw source material that belongs in "
        "attachments/files. Create pages only for stable, reusable knowledge too rich for a memory row. Read before "
        "updating or deleting, then pass expected_updated_at. Use edit_wiki for narrow exact changes, write_wiki for "
        "new pages or deliberate whole-page rewrites, and delete_wiki only for obsolete, misleading, duplicate, or "
        "user-removed pages. Keep paths stable, markdown concise, and home.md as a conventional map when useful."
        "</maintenance_policy>"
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
            "Use load_wiki(action='list') to inspect root pages."
            "</root_pages_truncation_notice>"
        )
    if directories_truncated:
        lines.append(
            "  <directory_truncation_notice>"
            "Use load_wiki(action='list') to inspect the wiki root."
            "</directory_truncation_notice>"
        )
    lines.append("</available_wiki>")
    return "\n".join(lines)


@prompt_block(
    name="available_wiki",
    agents=[],
    category="capabilities",
    configurable=True,
    ttl=300,
    agent_cache_scope="shared",
)
async def render() -> str:
    user_id = get_user_id()
    if not user_id:
        raise PromptBlockEmpty()
    try:
        page_count, summaries, directories = await asyncio.gather(
            count_wiki_pages(user_id),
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
