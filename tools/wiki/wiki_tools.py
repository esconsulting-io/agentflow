"""Tools for the user-owned wiki memory surface."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, NoReturn

from pydantic import Field

from framework.context.tool_context import get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.security.redaction import redact_value
from framework.wiki import (
    MAX_WIKI_PAGE_CHARS,
    MAX_WIKI_PATH_CHARS,
    MAX_WIKI_SEARCH_MATCHES,
    MAX_WIKI_SEARCH_QUERY_CHARS,
    MAX_WIKI_UPDATED_AT_CHARS,
    WIKI_EXPECTED_UPDATED_AT_PATTERN,
    WikiPageConflict,
    WikiPageNotFound,
    delete_wiki_page,
    edit_wiki_page,
    get_wiki_page,
    list_wiki_tree_entries,
    search_wiki,
    upsert_wiki_page,
    validate_wiki_expected_updated_at,
    validate_wiki_search_limit,
)

WikiLoadAction = Literal["read", "list", "search"]
WikiPath = Annotated[str, Field(min_length=1, max_length=MAX_WIKI_PATH_CHARS)]
WikiQuery = Annotated[str, Field(min_length=1, max_length=MAX_WIKI_SEARCH_QUERY_CHARS)]
WikiContent = Annotated[str, Field(max_length=MAX_WIKI_PAGE_CHARS)]
WikiLimit = Annotated[int, Field(ge=1, le=MAX_WIKI_SEARCH_MATCHES)]
WikiExpectedUpdatedAt = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_WIKI_UPDATED_AT_CHARS,
        pattern=WIKI_EXPECTED_UPDATED_AT_PATTERN,
    ),
]

WIKI_LOAD_ACTIONS: tuple[WikiLoadAction, ...] = ("read", "list", "search")
_WIKI_TEXT_INPUT_FIELDS = frozenset({"content", "old_text", "new_text"})
_MAX_TOOL_ERROR_INPUT_CHARS = 256


def _safe_tool_inputs(inputs: dict[str, object]) -> dict[str, object]:
    safe_inputs: dict[str, object] = {}
    for key, value in inputs.items():
        if key in _WIKI_TEXT_INPUT_FIELDS and isinstance(value, str):
            safe_inputs[key] = f"<omitted {len(value)} chars>"
        else:
            safe_inputs[key] = redact_value(
                value,
                max_depth=2,
                max_items=10,
                max_string=_MAX_TOOL_ERROR_INPUT_CHARS,
            )
    return safe_inputs


def _require_user_id(tool_name: str, inputs: dict[str, object]) -> str:
    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            message=f"{tool_name} requires user_id context.",
            tool_name=tool_name,
            error_type="WIKI_MEMORY_ERROR",
            is_retryable=False,
            inputs=_safe_tool_inputs(inputs),
        )
    return user_id


def _raise_tool_error(tool_name: str, message: str, inputs: dict[str, object]) -> NoReturn:
    raise ToolError(
        message=message,
        tool_name=tool_name,
        error_type="WIKI_MEMORY_ERROR",
        is_retryable=False,
        inputs=_safe_tool_inputs(inputs),
    )


def _format_updated_at(value: datetime) -> str:
    return value.isoformat()


def _format_page(path: str, content: str, updated_at: datetime) -> str:
    return f"path: {path}\nupdated_at: {_format_updated_at(updated_at)}\n\n{content}"


@tool(
    agent=[],
    name="load_wiki",
    label="Load Wiki",
    description=(
        "Read, list, or grep the user's wiki memory. This follows the load_skill pattern: one loader with "
        "action='read' | 'list' | 'search' and an optional relative path. The wiki is synthesized, living "
        "knowledge stored as a markdown page tree. List returns immediate child directories/pages only; use "
        "path to progressively explore one directory at a time. Use attachments/read_file for raw evidence."
    ),
    tags=["memory", "wiki"],
    group="Memory",
    icon="book",
    show_in_timeline=False,
    evictable=True,
)
async def load_wiki(
    action: WikiLoadAction = "read",
    path: WikiPath | None = None,
    query: WikiQuery | None = None,
    limit: WikiLimit = 20,
) -> str:
    """
    Args:
        action: One of "read", "list", or "search".
        path: Page path for read, or directory path for list/search. If omitted with action="read", reads home.md.
        query: Search term. Required for action="search".
        limit: Maximum list/search rows to return. Must be between 1 and 50.
    """
    inputs = {"action": action, "path": path, "query": query, "limit": limit}
    if action not in WIKI_LOAD_ACTIONS:
        _raise_tool_error("load_wiki", f"action must be one of: {', '.join(WIKI_LOAD_ACTIONS)}.", inputs)
    if action != "search" and query is not None:
        _raise_tool_error("load_wiki", "query is only valid when action='search'.", inputs)
    if action == "search" and (not isinstance(query, str) or not query.strip()):
        _raise_tool_error("load_wiki", "query is required for action='search'.", inputs)
    try:
        validated_limit = validate_wiki_search_limit(limit)
    except ValueError as e:
        _raise_tool_error("load_wiki", str(e), inputs)

    user_id = _require_user_id("load_wiki", inputs)
    try:
        if action == "list":
            rows = await list_wiki_tree_entries(user_id, directory=path, limit=validated_limit)
            if not rows:
                return "No wiki entries found."
            rendered_rows = []
            for row in rows:
                if row.kind == "directory":
                    rendered_rows.append(f"{row.path}/ ({row.page_count or 0} pages)")
                else:
                    updated_at = _format_updated_at(row.updated_at) if row.updated_at else "unknown"
                    rendered_rows.append(f"{row.path} ({row.size_chars or 0} chars, updated_at {updated_at})")
            return "\n".join(rendered_rows)
        if action == "read":
            read_path = path or "home.md"
            page = await get_wiki_page(user_id, read_path)
            if page is None:
                return f"Wiki page not found: {read_path}"
            return _format_page(page.path, page.content, page.updated_at)

        assert query is not None
        matches = await search_wiki(user_id, query, directory=path, limit=validated_limit)
        if not matches:
            return f"No wiki matches for '{query}'."
        return "\n".join(match.render() for match in matches)
    except ValueError as e:
        _raise_tool_error("load_wiki", str(e), inputs)


@tool(
    agent=[],
    name="write_wiki",
    label="Write Wiki",
    description=(
        "Create or replace one user wiki markdown page. Use for new pages or deliberate whole-page rewrites of "
        "durable, reusable knowledge (project notes, decisions, procedures, policies, reference guides, research "
        "summaries) that is too rich for a memory row — not short-lived task state, small atomic facts or preferences "
        "(those belong in Core/Archival memory), or raw source material (that belongs in attachments/files). Keep "
        "paths stable and markdown concise; use home.md as a conventional map when useful. Creates new pages when "
        "expected_updated_at is omitted; to update an existing page, read it first with load_wiki(read) and pass the "
        "returned expected_updated_at."
    ),
    tags=["memory", "wiki"],
    group="Memory",
    icon="book",
)
async def write_wiki(
    path: WikiPath,
    content: WikiContent,
    expected_updated_at: WikiExpectedUpdatedAt | None = None,
) -> str:
    """
    Args:
        path: Markdown page path relative to the wiki root, such as "projects/acme.md".
        content: Complete replacement content for the page.
        expected_updated_at: Required when updating an existing page; omit only for create.
    """
    inputs = {"path": path, "content": content, "expected_updated_at": expected_updated_at}
    user_id = _require_user_id("write_wiki", inputs)
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        page = await upsert_wiki_page(user_id, path, content, expected_updated_at=expected)
    except WikiPageConflict:
        if expected_updated_at is None:
            return "Wiki write rejected: page already exists. Read it first and pass expected_updated_at to update it."
        return "Wiki write conflicted with a concurrent update and was not applied."
    except ValueError as e:
        _raise_tool_error("write_wiki", str(e), inputs)
    return f"Wiki page saved: {page.path}\nupdated_at: {_format_updated_at(page.updated_at)}"


@tool(
    agent=[],
    name="edit_wiki",
    label="Edit Wiki",
    description=(
        "Apply an exact text replacement to one user wiki page — use for narrow, targeted changes rather than a "
        "whole-page rewrite. Read the page first with load_wiki(read); requires the returned expected_updated_at and "
        "rejects stale, missing, or ambiguous edits."
    ),
    tags=["memory", "wiki"],
    group="Memory",
    icon="book",
)
async def edit_wiki(
    path: WikiPath,
    old_text: Annotated[str, Field(min_length=1, max_length=MAX_WIKI_PAGE_CHARS)],
    new_text: WikiContent,
    expected_updated_at: WikiExpectedUpdatedAt,
) -> str:
    """
    Args:
        path: Markdown page path relative to the wiki root.
        old_text: Exact text to replace. Must appear exactly once.
        new_text: Replacement text.
        expected_updated_at: Timestamp returned by load_wiki(read).
    """
    inputs = {
        "path": path,
        "old_text": old_text,
        "new_text": new_text,
        "expected_updated_at": expected_updated_at,
    }
    user_id = _require_user_id("edit_wiki", inputs)
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        page = await edit_wiki_page(
            user_id,
            path,
            old_text,
            new_text,
            expected_updated_at=expected,
        )
    except WikiPageConflict:
        return "Wiki edit conflicted with a concurrent update and was not applied."
    except WikiPageNotFound:
        return "Wiki edit rejected: page not found."
    except ValueError as e:
        _raise_tool_error("edit_wiki", str(e), inputs)
    return f"Wiki page edited: {page.path}\nupdated_at: {_format_updated_at(page.updated_at)}"


@tool(
    agent=[],
    name="delete_wiki",
    label="Delete Wiki",
    description=(
        "Delete one user wiki page. Use only for obsolete, misleading, duplicate, or user-removed synthesized wiki "
        "pages. Read the page first with load_wiki(read); requires the returned expected_updated_at and rejects "
        "stale deletes."
    ),
    tags=["memory", "wiki"],
    group="Memory",
    icon="trash",
)
async def delete_wiki(
    path: WikiPath,
    expected_updated_at: WikiExpectedUpdatedAt,
) -> str:
    """
    Args:
        path: Markdown page path relative to the wiki root.
        expected_updated_at: Timestamp returned by load_wiki(read).
    """
    inputs = {"path": path, "expected_updated_at": expected_updated_at}
    user_id = _require_user_id("delete_wiki", inputs)
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        await delete_wiki_page(user_id, path, expected_updated_at=expected)
    except WikiPageConflict:
        return "Wiki delete conflicted with a concurrent update and was not applied."
    except WikiPageNotFound:
        return "Wiki delete rejected: page not found."
    except ValueError as e:
        _raise_tool_error("delete_wiki", str(e), inputs)
    return f"Wiki page deleted: {path}"
