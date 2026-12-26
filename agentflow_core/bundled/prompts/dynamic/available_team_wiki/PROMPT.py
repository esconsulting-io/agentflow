"""Available team wiki block — the tenant's shared team wiki, for agents an extension enabled it for.

The block renders only when ``load_wiki`` is callable and the agent is registered with
``register_agent_team_wiki``. It lists the entries of the registered index page (list items and table rows), or,
without that page, a map of the team wiki's top-level directories and root pages. Team pages are the same for every
member, so the block is cached per tenant and agent and evicted whenever a team page changes.
"""

from __future__ import annotations

import asyncio
from html import escape
import re

from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.database.base import WikiDirectorySummaryData, WikiPageSummaryData
from agentflow_core.evals.context import active_prompt_eval_environment
from agentflow_core.installation.contributions import extension_contribution_registry
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import PromptContext, prompt_block
from agentflow_core.prompts.catalog_block import make_tool_scope_key, tools_available
from agentflow_core.prompts.errors import PromptBlockEmpty, SkipPromptBlockCache
from agentflow_core.security.redaction import redact_text
from agentflow_core.wiki_spaces import TEAM_WIKI
from agentflow_core.wiki_summaries import (
    list_wiki_directory_summaries,
    list_wiki_page_summaries,
    read_wiki_page_for_prompt,
)

MAX_INDEX_ENTRIES = 50
MAX_INDEX_ENTRY_CHARS = 200
MAX_ROOT_PAGES = 12
MAX_TOP_LEVEL_DIRECTORIES = 12
# The service principal never owns the team wiki; storage ignores the reader for team rows.
_TEAM_READER = "team-wiki-prompt"
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?P<text>\S.*)$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
TEAM_WIKI_UNAVAILABLE_NOTE = (
    "<available_team_wiki>\n"
    "  <unavailable>The team wiki is temporarily unavailable, so its pages are not listed here. It is not empty: "
    "do not tell the user it has no pages or create a page to replace one that may already exist.</unavailable>\n"
    "</available_team_wiki>"
)
_USAGE = (
    "  <usage>Pages shared by everyone in this workspace. Read and change them with the wiki tools and "
    'scope="team"; search them with load_wiki action="search" mode="fulltext".</usage>'
)

logger = get_logger()

_load_wiki_scope_key = make_tool_scope_key("load_wiki")


def _attr(value: str) -> str:
    return escape(value, quote=True)


def index_entries(content: str) -> tuple[list[str], bool]:
    """The index page's list items and table rows (not separator rows), each shortened; and whether more exist."""
    entries: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            if _TABLE_SEPARATOR.match(stripped):
                continue
            entry = stripped
        else:
            match = _LIST_ITEM.match(line)
            if match is None:
                continue
            entry = match.group("text").strip()
        if len(entries) == MAX_INDEX_ENTRIES:
            return entries, True
        if len(entry) > MAX_INDEX_ENTRY_CHARS:
            entry = entry[: MAX_INDEX_ENTRY_CHARS - 1] + "…"
        entries.append(entry)
    return entries, False


def render_index(index_path: str, entries: list[str], truncated: bool) -> str:
    lines = ["<available_team_wiki>", _USAGE, f'  <index path="{_attr(index_path)}">']
    lines.extend(f"    <entry>{escape(entry, quote=False)}</entry>" for entry in entries)
    lines.append("  </index>")
    if truncated:
        lines.append(f"  <more_available>read {_attr(index_path)} for every entry</more_available>")
    lines.append("</available_team_wiki>")
    return "\n".join(lines)


def render_map(pages: list[WikiPageSummaryData], directories: list[WikiDirectorySummaryData]) -> str:
    root_pages = sorted(page.path for page in pages if "/" not in page.path)
    lines = ["<available_team_wiki>", _USAGE]
    if directories:
        lines.append("  <top_level_directories>")
        lines.extend(
            f'    <directory name="{_attr(directory.name)}" pages="{directory.page_count}" />'
            for directory in directories[:MAX_TOP_LEVEL_DIRECTORIES]
        )
        lines.append("  </top_level_directories>")
    if root_pages:
        lines.append("  <root_pages>")
        lines.extend(f'    <page path="{_attr(path)}" />' for path in root_pages[:MAX_ROOT_PAGES])
        lines.append("  </root_pages>")
    if len(root_pages) > MAX_ROOT_PAGES or len(directories) > MAX_TOP_LEVEL_DIRECTORIES:
        lines.append("  <more_available>true</more_available>")
    lines.append("</available_team_wiki>")
    return "\n".join(lines)


@prompt_block(
    name="available_team_wiki",
    category="capabilities",
    configurable=True,
    ttl=300,
    cache_scope="tenant",
    agent_cache_scope="agent",
    scope_key=_load_wiki_scope_key,
)
async def render(ctx: PromptContext) -> str:
    if not tools_available("load_wiki") or active_prompt_eval_environment() is not None:
        raise PromptBlockEmpty()
    access = extension_contribution_registry.team_wiki_agent(ctx.agent_name)
    if access is None:
        raise PromptBlockEmpty()
    try:
        index = await read_wiki_page_for_prompt(_TEAM_READER, access.index_path, partition=TEAM_WIKI)
        if index is not None:
            entries, truncated = index_entries(index.content)
            if entries:
                return render_index(access.index_path, entries, truncated)
        pages, directories = await asyncio.gather(
            list_wiki_page_summaries(_TEAM_READER, limit=MAX_ROOT_PAGES + 1, partition=TEAM_WIKI),
            list_wiki_directory_summaries(_TEAM_READER, limit=MAX_TOP_LEVEL_DIRECTORIES + 1, partition=TEAM_WIKI),
        )
    except SQLAlchemyError as e:
        logger.warning(
            "Team wiki prompt map unavailable",
            event="prompt.available_team_wiki_failed",
            data={"error_type": type(e).__name__, "message": redact_text(str(e))},
        )
        raise SkipPromptBlockCache(TEAM_WIKI_UNAVAILABLE_NOTE, reason="wiki storage unavailable") from e
    if not pages and not directories:
        raise PromptBlockEmpty()
    return render_map(pages, directories)
