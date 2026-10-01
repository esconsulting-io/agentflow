"""Tools removed from the catalog whose names still appear in stored conversations.

A retired name is never executed. Stored calls and results replay as history data; a re-issued call returns a
``TOOL_RETIRED`` error naming the replacement call, and ``evictable`` keeps old payloads eligible for history
eviction exactly as when the tool was registered.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any
import uuid

from framework.exceptions import ToolError

TOOL_RETIRED_ERROR_TYPE = "TOOL_RETIRED"


@dataclass(frozen=True, slots=True)
class RetiredTool:
    name: str
    evictable: bool
    redirect: Callable[[Mapping[str, Any]], str]


def _call(name: str, **arguments: Any) -> str:
    rendered = ", ".join(f"{key}={json.dumps(value)}" for key, value in arguments.items())
    return f"{name}({rendered})"


def _read_file_redirect(arguments: Mapping[str, Any]) -> str:
    path = arguments.get("path")
    if isinstance(path, str) and path.startswith("kb://"):
        start_line = arguments.get("start_line")
        call = (
            _call("read_kb_document", source=path, start_line=start_line)
            if type(start_line) is int and start_line > 1
            else _call("read_kb_document", source=path)
        )
        return f"read_file was retired. Read knowledge-base documents with {call}."
    if isinstance(path, str):
        try:
            file_id = str(uuid.UUID(path))
        except ValueError:
            return (
                "read_file was retired, and workspace files no longer exist. Files you wrote are attachments: list "
                'them with search_attachments(origin="generated") and read one with read_attachment(file_id).'
            )
        cursor = arguments.get("cursor")
        call = (
            _call("read_attachment", file_id=file_id, cursor=cursor)
            if isinstance(cursor, str) and cursor
            else _call("read_attachment", file_id=file_id)
        )
        return f"read_file was retired. Read this attachment with {call}."
    return (
        "read_file was retired. Read attachments with read_attachment(file_id, cursor) and knowledge-base "
        "documents with read_kb_document(source)."
    )


RETIRED_TOOLS: dict[str, RetiredTool] = {
    tool.name: tool
    for tool in (
        RetiredTool(name="read_file", evictable=True, redirect=_read_file_redirect),
        RetiredTool(
            name="list_directory",
            evictable=False,
            redirect=lambda _arguments: (
                "list_directory was retired. Files you wrote are attachments: call "
                'search_attachments(origin="generated").'
            ),
        ),
        RetiredTool(
            name="list_knowledge_bases",
            evictable=False,
            redirect=lambda _arguments: (
                "list_knowledge_bases was retired. Your knowledge bases (id, name, description) are listed in "
                "<available_knowledge_bases> in your context; pass their ids to retrieval."
            ),
        ),
    )
}


def retired_tool_error(tool_name: str, raw_arguments: str) -> ToolError | None:
    """Return the ``TOOL_RETIRED`` error for a retired name, or ``None`` for any other name.

    The arguments only shape the redirect text; a call whose arguments are not a JSON object still gets the
    tool's general redirect.
    """
    retired = RETIRED_TOOLS.get(tool_name)
    if retired is None:
        return None
    try:
        parsed = json.loads(raw_arguments) if raw_arguments else {}
    except json.JSONDecodeError:
        parsed = {}
    arguments = parsed if isinstance(parsed, dict) else {}
    return ToolError(
        message=retired.redirect(arguments),
        tool_name=tool_name,
        error_type=TOOL_RETIRED_ERROR_TYPE,
        is_retryable=False,
    )


__all__ = ["RETIRED_TOOLS", "TOOL_RETIRED_ERROR_TYPE", "RetiredTool", "retired_tool_error"]
