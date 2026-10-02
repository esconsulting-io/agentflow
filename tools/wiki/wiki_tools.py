"""Tools for the user-owned wiki memory surface."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, NoReturn

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text, redact_value
from framework.tools.runtime_context import ToolRuntimeContext, require_runtime_user_id
from framework.wiki import (
    MAX_WIKI_PAGE_CHARS,
    MAX_WIKI_PATH_CHARS,
    MAX_WIKI_SEARCH_CURSOR_CHARS,
    MAX_WIKI_SEARCH_MATCHES,
    MAX_WIKI_SEARCH_QUERY_CHARS,
    MAX_WIKI_UPDATED_AT_CHARS,
    WIKI_EXPECTED_UPDATED_AT_PATTERN,
    WikiEditTextAmbiguous,
    WikiEditTextNotFound,
    WikiPageConflict,
    WikiPageExists,
    WikiPageMoveCollision,
    WikiPageNotFound,
    delete_wiki_page,
    edit_wiki_page,
    get_wiki_page,
    list_wiki_tree_page,
    move_wiki_page,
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
WikiCursor = Annotated[str, Field(min_length=1, max_length=MAX_WIKI_SEARCH_CURSOR_CHARS)]
WikiExpectedUpdatedAt = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_WIKI_UPDATED_AT_CHARS,
        pattern=WIKI_EXPECTED_UPDATED_AT_PATTERN,
    ),
]
WikiErrorType = Literal[
    "WIKI_PAGE_EXISTS",
    "WIKI_PAGE_CONFLICT",
    "WIKI_PAGE_NOT_FOUND",
    "WIKI_DESTINATION_EXISTS",
    "WIKI_EDIT_TEXT_NOT_FOUND",
    "WIKI_EDIT_TEXT_AMBIGUOUS",
    "VALIDATION_ERROR",
    "MISSING_CONTEXT",
    "STORAGE_UNAVAILABLE",
]

WIKI_LOAD_ACTIONS: tuple[WikiLoadAction, ...] = ("read", "list", "search")
_WIKI_TEXT_INPUT_FIELDS = frozenset({"content", "old_text", "new_text"})
_MAX_TOOL_ERROR_INPUT_CHARS = 256
_FIND_PAGE_HINT = "Use load_wiki(action='list' or action='search') to find the path."

logger = get_logger()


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


def _raise_wiki_error(
    tool_name: str,
    error_type: WikiErrorType,
    message: str,
    inputs: dict[str, object],
) -> NoReturn:
    """Reject a wiki tool call: log the rejection, then raise a typed, non-retryable error."""
    logger.info(
        f"{tool_name} rejected",
        event="wiki_tool_rejected",
        data={"tool_name": tool_name, "error_type": error_type},
    )
    raise ToolError(
        message=redact_text(message),
        tool_name=tool_name,
        error_type=error_type,
        is_retryable=False,
        inputs=_safe_tool_inputs(inputs),
    )


def _raise_storage_unavailable(tool_name: str, action: str, inputs: dict[str, object]) -> NoReturn:
    _raise_wiki_error(
        tool_name,
        "STORAGE_UNAVAILABLE",
        f"The wiki page could not be {action} because of a database error; do not retry in this turn.",
        inputs,
    )


def _raise_conflict(tool_name: str, error: WikiPageConflict, unchanged: str, inputs: dict[str, object]) -> NoReturn:
    current = _format_updated_at(error.current_updated_at) if error.current_updated_at is not None else "unknown"
    _raise_wiki_error(
        tool_name,
        "WIKI_PAGE_CONFLICT",
        f"{error.path} changed after you read it (current updated_at {current}); {unchanged}. Re-read it with "
        "load_wiki(action='read') and retry with the new updated_at if the change still applies.",
        inputs,
    )


def _raise_not_found(tool_name: str, error: WikiPageNotFound, unchanged: str, inputs: dict[str, object]) -> NoReturn:
    _raise_wiki_error(
        tool_name,
        "WIKI_PAGE_NOT_FOUND",
        f"Wiki page not found: {error.path}; {unchanged}. {_FIND_PAGE_HINT}",
        inputs,
    )


def _format_updated_at(value: datetime) -> str:
    return value.isoformat()


def _format_page(path: str, content: str, updated_at: datetime) -> str:
    return f"path: {path}\nupdated_at: {_format_updated_at(updated_at)}\n\n{content}"


@tool(
    name="load_wiki",
    label="Load Wiki",
    description=(
        "Read, list, or grep the user's wiki memory. This follows the load_skill pattern: one loader with "
        "action='read' | 'list' | 'search'. The relative path identifies a page for read and a directory for "
        "list/search; omitting it for read loads home.md. The wiki is synthesized, living knowledge stored as a "
        "markdown page tree. List returns immediate child directories/pages only; use path to progressively explore "
        "one directory at a time and pass next_cursor back as cursor while has_more is true. Use attachments/read_file "
        "for raw evidence."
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
    cursor: WikiCursor | None = None,
    limit: WikiLimit = 20,
    *,
    runtime: ToolRuntimeContext,
) -> str:
    """
    Args:
        action: One of "read", "list", or "search".
        path: Page path for read, or directory path for list/search. If omitted with action="read", reads home.md.
        query: Search term. Required for action="search".
        cursor: Opaque continuation cursor returned by a prior list/search call.
        limit: Maximum list/search rows to return. Must be between 1 and 50.
    """
    inputs = {"action": action, "path": path, "query": query, "cursor": cursor, "limit": limit}
    if action not in WIKI_LOAD_ACTIONS:
        _raise_wiki_error(
            "load_wiki", "VALIDATION_ERROR", f"action must be one of: {', '.join(WIKI_LOAD_ACTIONS)}.", inputs
        )
    if action != "search" and query is not None:
        _raise_wiki_error("load_wiki", "VALIDATION_ERROR", "query is only valid when action='search'.", inputs)
    if action == "search" and (not isinstance(query, str) or not query.strip()):
        _raise_wiki_error("load_wiki", "VALIDATION_ERROR", "query is required for action='search'.", inputs)
    if action == "read" and cursor is not None:
        _raise_wiki_error(
            "load_wiki", "VALIDATION_ERROR", "cursor is only valid when action='list' or action='search'.", inputs
        )
    if action == "read" and path is not None and not path.endswith(".md"):
        _raise_wiki_error(
            "load_wiki",
            "VALIDATION_ERROR",
            "path for action='read' must end with .md; use action='list' to browse a directory.",
            inputs,
        )
    try:
        validated_limit = validate_wiki_search_limit(limit)
    except ValueError as e:
        _raise_wiki_error("load_wiki", "VALIDATION_ERROR", str(e), inputs)

    user_id = require_runtime_user_id(runtime, "load_wiki")
    try:
        if action == "list":
            page = await list_wiki_tree_page(user_id, directory=path, cursor=cursor, limit=validated_limit)
            rendered_rows = ["entries:"]
            for row in page.entries:
                if row.kind == "directory":
                    rendered_rows.append(f"- {row.path}/ ({row.page_count} pages)")
                else:
                    rendered_rows.append(
                        f"- {row.path} ({row.size_chars} chars, updated_at {_format_updated_at(row.updated_at)})"
                    )
            if not page.entries:
                rendered_rows.append("(none)")
            rendered_rows.extend(
                (
                    f"has_more: {str(page.has_more).lower()}",
                    f"next_cursor: {page.next_cursor if page.next_cursor is not None else 'null'}",
                )
            )
            if page.has_more:
                rendered_rows.append(
                    "continuation: Call load_wiki again with action='list', the same path and limit, and cursor set "
                    "exactly to next_cursor."
                )
            return "\n".join(rendered_rows)
        if action == "read":
            read_path = path or "home.md"
            page = await get_wiki_page(user_id, read_path)
            if page is None:
                _raise_wiki_error(
                    "load_wiki", "WIKI_PAGE_NOT_FOUND", f"Wiki page not found: {read_path}. {_FIND_PAGE_HINT}", inputs
                )
            return _format_page(page.path, page.content, page.updated_at)

        assert query is not None
        search_page = await search_wiki(user_id, query, directory=path, cursor=cursor, limit=validated_limit)
        rendered_rows = ["matches:"]
        rendered_rows.extend(f"- {match.render()}" for match in search_page.matches)
        if not search_page.matches:
            rendered_rows.append("(none)")
        rendered_rows.extend(
            (
                f"has_more: {str(search_page.has_more).lower()}",
                f"next_cursor: {search_page.next_cursor if search_page.next_cursor is not None else 'null'}",
            )
        )
        if search_page.has_more:
            rendered_rows.append(
                "continuation: Call load_wiki again with action='search', the same path, query, and limit, and "
                "cursor set exactly to next_cursor."
            )
        return "\n".join(rendered_rows)
    except ValueError as e:
        _raise_wiki_error("load_wiki", "VALIDATION_ERROR", str(e), inputs)
    except SQLAlchemyError:
        _raise_storage_unavailable("load_wiki", "read", inputs)


@tool(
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
    *,
    runtime: ToolRuntimeContext,
) -> str:
    """
    Args:
        path: Markdown page path relative to the wiki root, such as "projects/acme.md".
        content: Complete replacement content for the page.
        expected_updated_at: Required when updating an existing page; omit only for create.
    """
    inputs = {"path": path, "content": content, "expected_updated_at": expected_updated_at}
    user_id = require_runtime_user_id(runtime, "write_wiki")
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        page = await upsert_wiki_page(user_id, path, content, expected_updated_at=expected)
    except WikiPageExists:
        _raise_wiki_error(
            "write_wiki",
            "WIKI_PAGE_EXISTS",
            f"Wiki page already exists: {path}; nothing was written. To replace it, read it with "
            "load_wiki(action='read') and pass its updated_at as expected_updated_at; or choose another path.",
            inputs,
        )
    except WikiPageConflict as e:
        _raise_conflict("write_wiki", e, "nothing was written", inputs)
    except WikiPageNotFound:
        _raise_wiki_error(
            "write_wiki",
            "WIKI_PAGE_NOT_FOUND",
            f"Wiki page no longer exists: {path}; nothing was written. Omit expected_updated_at to create it again.",
            inputs,
        )
    except ValueError as e:
        _raise_wiki_error("write_wiki", "VALIDATION_ERROR", str(e), inputs)
    except SQLAlchemyError:
        _raise_storage_unavailable("write_wiki", "saved", inputs)
    return f"Wiki page saved: {page.path}\nupdated_at: {_format_updated_at(page.updated_at)}"


@tool(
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
    *,
    runtime: ToolRuntimeContext,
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
    user_id = require_runtime_user_id(runtime, "edit_wiki")
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        page = await edit_wiki_page(
            user_id,
            path,
            old_text,
            new_text,
            expected_updated_at=expected,
        )
    except WikiPageConflict as e:
        _raise_conflict("edit_wiki", e, "nothing was changed", inputs)
    except WikiPageNotFound as e:
        _raise_not_found("edit_wiki", e, "nothing was changed", inputs)
    except WikiEditTextNotFound:
        _raise_wiki_error(
            "edit_wiki",
            "WIKI_EDIT_TEXT_NOT_FOUND",
            f"old_text does not occur in {path}; nothing was changed. Copy it exactly from load_wiki(action='read'), "
            "including whitespace.",
            inputs,
        )
    except WikiEditTextAmbiguous as e:
        _raise_wiki_error(
            "edit_wiki",
            "WIKI_EDIT_TEXT_AMBIGUOUS",
            f"old_text occurs {e.occurrences} times in {path}; nothing was changed. Include surrounding text so it "
            "matches exactly once.",
            inputs,
        )
    except ValueError as e:
        _raise_wiki_error("edit_wiki", "VALIDATION_ERROR", str(e), inputs)
    except SQLAlchemyError:
        _raise_storage_unavailable("edit_wiki", "edited", inputs)
    return f"Wiki page edited: {page.path}\nupdated_at: {_format_updated_at(page.updated_at)}"


@tool(
    name="move_wiki",
    label="Move Wiki Page",
    description=(
        "Atomically rename or move one user wiki page without copying or deleting it. Read the source page first "
        "with load_wiki(read), then pass its updated_at as expected_updated_at. The move preserves page content and "
        "created_at, advances updated_at as the new CAS token, and rejects stale sources or existing destinations."
    ),
    tags=["memory", "wiki"],
    group="Memory",
    icon="book",
)
async def move_wiki(
    source_path: WikiPath,
    destination_path: WikiPath,
    expected_updated_at: WikiExpectedUpdatedAt,
    *,
    runtime: ToolRuntimeContext,
) -> str:
    """
    Args:
        source_path: Existing markdown page path relative to the wiki root.
        destination_path: New markdown page path relative to the wiki root.
        expected_updated_at: Timestamp returned by load_wiki(read) for the source page.
    """
    inputs = {
        "source_path": source_path,
        "destination_path": destination_path,
        "expected_updated_at": expected_updated_at,
    }
    user_id = require_runtime_user_id(runtime, "move_wiki")
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        if expected is None:
            _raise_wiki_error("move_wiki", "VALIDATION_ERROR", "expected_updated_at is required.", inputs)
        page = await move_wiki_page(
            user_id,
            source_path,
            destination_path,
            expected_updated_at=expected,
        )
    except WikiPageMoveCollision:
        _raise_wiki_error(
            "move_wiki",
            "WIKI_DESTINATION_EXISTS",
            f"Destination {destination_path} already exists; nothing was moved. Choose another destination_path, or "
            "merge into it with edit_wiki or write_wiki and then delete_wiki the source.",
            inputs,
        )
    except WikiPageConflict as e:
        _raise_conflict("move_wiki", e, "nothing was moved", inputs)
    except WikiPageNotFound as e:
        _raise_not_found("move_wiki", e, "nothing was moved", inputs)
    except ValueError as e:
        _raise_wiki_error("move_wiki", "VALIDATION_ERROR", str(e), inputs)
    except SQLAlchemyError:
        _raise_storage_unavailable("move_wiki", "moved", inputs)
    return (
        f"Wiki page moved: {source_path} -> {page.path}\n"
        f"created_at: {_format_updated_at(page.created_at)}\n"
        f"updated_at: {_format_updated_at(page.updated_at)}"
    )


@tool(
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
    *,
    runtime: ToolRuntimeContext,
) -> str:
    """
    Args:
        path: Markdown page path relative to the wiki root.
        expected_updated_at: Timestamp returned by load_wiki(read).
    """
    inputs = {"path": path, "expected_updated_at": expected_updated_at}
    user_id = require_runtime_user_id(runtime, "delete_wiki")
    try:
        expected = validate_wiki_expected_updated_at(expected_updated_at)
        await delete_wiki_page(user_id, path, expected_updated_at=expected)
    except WikiPageConflict as e:
        _raise_conflict("delete_wiki", e, "nothing was deleted", inputs)
    except WikiPageNotFound as e:
        _raise_not_found("delete_wiki", e, "nothing was deleted", inputs)
    except ValueError as e:
        _raise_wiki_error("delete_wiki", "VALIDATION_ERROR", str(e), inputs)
    except SQLAlchemyError:
        _raise_storage_unavailable("delete_wiki", "deleted", inputs)
    return f"Wiki page deleted: {path}"
