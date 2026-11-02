"""Available wiki block — compact map of user-owned synthesized memory pages."""

from __future__ import annotations

import asyncio
from datetime import datetime
from html import escape

from framework.context.tool_context import get_user_id
from framework.database.base import WikiDirectorySummaryData, WikiPageSummaryData
from framework.evals.context import active_prompt_eval_environment
from framework.evals.dispatcher import get_eval_environment_initial_state_value
from framework.execution.runtime_partition import PersonalScopePartitionRequired
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache, prompt_block, wrap_prompt_block
from framework.prompts.catalog_block import make_tool_scope_key, tools_enabled
from framework.security.redaction import redact_text
from framework.wiki import WikiScopePartition, list_wiki_directory_summaries, list_wiki_page_summaries, wiki_service

MAX_ROOT_PAGES = 12
MAX_ROOT_PAGE_QUERY_ROWS = MAX_ROOT_PAGES + 1
MAX_TOP_LEVEL_DIRECTORIES = 12
MAX_TOP_LEVEL_DIRECTORY_QUERY_ROWS = MAX_TOP_LEVEL_DIRECTORIES + 1

logger = get_logger()


def _wiki_scope_key() -> str:
    eval_environment = active_prompt_eval_environment() or "live"
    base_key = f"{make_tool_scope_key('load_wiki')()}|eval-environment:{eval_environment}"
    try:
        scope_partition_key = wiki_service.active_wiki_scope_partition()
    except PersonalScopePartitionRequired:
        # The builder omits the block for the same reason; never share a key with the legacy map.
        return f"{base_key}|partition:unavailable"
    if scope_partition_key is None:
        return base_key
    return f"{base_key}|partition:{scope_partition_key}"


def _attr(value: str) -> str:
    return escape(value, quote=True)


def _render_xml(
    pages: list[WikiPageSummaryData],
    directories: list[WikiDirectorySummaryData],
) -> str:
    visible_directories = directories[:MAX_TOP_LEVEL_DIRECTORIES]
    # Sorted here, not at the call sites: this block renders inside the cached
    # system prefix, so identical wiki state must produce identical bytes. The
    # live query already returns root pages in path order; an eval environment
    # supplies them in mapping order.
    root_page_paths = sorted(page.path for page in pages if "/" not in page.path)
    root_pages = root_page_paths[:MAX_ROOT_PAGES]
    root_pages_truncated = len(root_page_paths) > MAX_ROOT_PAGES
    directories_truncated = len(directories) > MAX_TOP_LEVEL_DIRECTORIES

    lines: list[str] = []
    if visible_directories:
        lines.append("  <top_level_directories>")
        for directory in visible_directories:
            lines.append(f'    <directory name="{_attr(directory.name)}" pages="{directory.page_count}" />')
        lines.append("  </top_level_directories>")
    else:
        lines.append("  <top_level_directories />")

    lines.append("")
    if root_pages:
        lines.append("  <root_pages>")
        for path in root_pages:
            lines.append(f'    <page path="{_attr(path)}" />')
        lines.append("  </root_pages>")
    else:
        lines.append("  <root_pages />")

    if root_pages_truncated or directories_truncated:
        lines.extend(("", "  <more_available>true</more_available>"))
    return wrap_prompt_block("available_wiki", "\n".join(lines))


@prompt_block(
    name="available_wiki",
    category="capabilities",
    configurable=True,
    ttl=300,
    agent_cache_scope="shared",
    scope_key=_wiki_scope_key,
)
async def render() -> str:
    user_id = get_user_id()
    if not user_id:
        raise PromptBlockEmpty()
    if not tools_enabled("load_wiki"):
        raise SkipPromptBlockCache("", reason="load_wiki unavailable")
    eval_environment = active_prompt_eval_environment()
    if eval_environment is not None:
        raw_pages = get_eval_environment_initial_state_value(eval_environment, "wiki_pages")
        if not isinstance(raw_pages, dict):
            raise ValueError(f"Eval environment {eval_environment!r} does not define wiki_pages")
        pages: list[WikiPageSummaryData] = []
        directory_counts: dict[str, int] = {}
        for path, page in raw_pages.items():
            if not isinstance(path, str) or not path or not isinstance(page, dict):
                raise ValueError("Eval environment wiki_pages must map exact paths to page objects")
            updated_at = page.get("updated_at")
            content = page.get("content")
            if not isinstance(updated_at, str) or not isinstance(content, str):
                raise ValueError(f"Eval environment wiki page {path!r} must define updated_at and content strings")
            timestamp = datetime.fromisoformat(updated_at)
            pages.append(
                WikiPageSummaryData(
                    owner_user_id=user_id,
                    path=path,
                    size_chars=len(content),
                    created_at=timestamp,
                    updated_at=timestamp,
                )
            )
            if "/" in path:
                directory = path.split("/", 1)[0]
                directory_counts[directory] = directory_counts.get(directory, 0) + 1
        if not pages:
            raise PromptBlockEmpty()
        directories = [
            WikiDirectorySummaryData(name=name, page_count=count) for name, count in sorted(directory_counts.items())
        ]
        return _render_xml(pages, directories)
    try:
        partition = WikiScopePartition(wiki_service.active_wiki_scope_partition())
        summaries, directories = await asyncio.gather(
            list_wiki_page_summaries(user_id, limit=MAX_ROOT_PAGE_QUERY_ROWS, partition=partition),
            list_wiki_directory_summaries(user_id, limit=MAX_TOP_LEVEL_DIRECTORY_QUERY_ROWS, partition=partition),
        )
        if not summaries and not directories:
            raise PromptBlockEmpty()
    except PromptBlockEmpty:
        raise
    except Exception as e:  # noqa: BLE001 — prompt rendering should degrade if wiki storage is unavailable
        logger.warning(
            "Wiki prompt map unavailable",
            event="prompt.available_wiki_failed",
            data={"error_type": type(e).__name__, "message": redact_text(str(e))},
        )
        raise PromptBlockEmpty() from e

    return _render_xml(summaries, directories)
