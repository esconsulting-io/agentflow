"""Slack tool helpers — input validation, response-shape validation, and
compact response decoders.

Lives separately from ``slack_tools.py`` so the tool module focuses on tool
definitions + Slack-specific orchestration without drowning in input-shape
plumbing.
"""

from datetime import datetime, timezone
import re
from typing import Any

from framework.exceptions import ToolError

SLACK_CONVERSATION_TYPES = frozenset({"public_channel", "private_channel", "direct_message", "group_direct_message"})
MAX_SLACK_CHANNEL_LIMIT = 200
MAX_SLACK_USER_LIMIT = 50
MAX_SLACK_HISTORY_LIMIT = 100
MAX_SLACK_SEARCH_LIMIT = 100
MAX_SLACK_FILE_IDS = 10
MAX_SLACK_QUERY_CHARS = 500
MAX_SLACK_CHANNEL_CHARS = 512
MAX_SLACK_MESSAGE_CHARS = 40000
MAX_SLACK_RESULT_TEXT_CHARS = 2000
MAX_SLACK_CURSOR_CHARS = 1024
MAX_SLACK_NOTE_UUID_CHARS = 128
MAX_SLACK_REACTION_CHARS = 100
MAX_SLACK_FILE_ID_CHARS = 256
MAX_SLACK_SCHEDULED_AT_CHARS = 64
MAX_SLACK_TS_CHARS = 32
SLACK_TS_PATTERN = r"^\d+(?:\.\d+)?$"
SLACK_TS_RE = re.compile(SLACK_TS_PATTERN)


def require_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    if max_chars is not None and len(value) > max_chars:
        raise ToolError(f"{field_name} cannot exceed {max_chars} characters", tool_name=tool_name)
    return value


def optional_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str | None:
    if value is None:
        return None
    return require_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)


def require_structured_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str:
    text = require_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)
    if text != text.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    return text


def optional_structured_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str | None:
    if value is None:
        return None
    return require_structured_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)


def validate_int_range(value: Any, *, field_name: str, minimum: int, maximum: int, tool_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(
            f"{field_name} must be an integer between {minimum} and {maximum}",
            tool_name=tool_name,
        )
    if value < minimum or value > maximum:
        raise ToolError(f"{field_name} must be between {minimum} and {maximum}", tool_name=tool_name)
    return value


def require_response_object(value: Any, *, field_name: str, tool_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ToolError(f"{field_name} response is malformed", tool_name=tool_name)
    return value


def require_response_list(value: Any, *, field_name: str, tool_name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ToolError(f"{field_name} response is malformed", tool_name=tool_name)
    return value


def validate_slack_ts(value: Any, *, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    if value != value.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    if len(value) > MAX_SLACK_TS_CHARS:
        raise ToolError(f"{field_name} cannot exceed {MAX_SLACK_TS_CHARS} characters", tool_name=tool_name)
    if not SLACK_TS_RE.match(value):
        raise ToolError(f"{field_name} must be a Slack timestamp like 1737678000.123456", tool_name=tool_name)
    return value


def validate_optional_slack_ts(value: Any, *, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    return validate_slack_ts(value, field_name=field_name, tool_name=tool_name)


def validate_file_ids(file_ids: list[str] | None, *, tool_name: str) -> list[str]:
    if file_ids is None:
        return []
    if not isinstance(file_ids, list):
        raise ToolError("file_ids must be a list of file ID strings", tool_name=tool_name)
    if not file_ids:
        raise ToolError("file_ids must include at least one file ID", tool_name=tool_name)
    if len(file_ids) > MAX_SLACK_FILE_IDS:
        raise ToolError(f"file_ids cannot include more than {MAX_SLACK_FILE_IDS} files", tool_name=tool_name)

    validated: list[str] = []
    seen: set[str] = set()
    for file_id in file_ids:
        if not isinstance(file_id, str) or not file_id:
            raise ToolError("file_ids[] is required", tool_name=tool_name)
        if file_id != file_id.strip():
            raise ToolError("file_ids[] cannot contain surrounding whitespace", tool_name=tool_name)
        if len(file_id) > MAX_SLACK_FILE_ID_CHARS:
            raise ToolError(f"file_ids[] cannot exceed {MAX_SLACK_FILE_ID_CHARS} characters", tool_name=tool_name)
        if file_id in seen:
            raise ToolError(f"file_ids contains duplicate file ID `{file_id}`", tool_name=tool_name)
        seen.add(file_id)
        validated.append(file_id)
    return validated


def truncate_text(value: Any, *, max_chars: int = MAX_SLACK_RESULT_TEXT_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "..."


def _is_empty_value(value: Any) -> bool:
    return value is None or value == "" or (isinstance(value, (list, dict)) and len(value) == 0)


def prune_empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: cleaned for key, item in value.items() if not _is_empty_value(cleaned := prune_empty(item))}
    if isinstance(value, list):
        return [cleaned for item in value if not _is_empty_value(cleaned := prune_empty(item))]
    return value


def compact_slack_file(file: Any) -> dict[str, Any] | None:
    if not isinstance(file, dict):
        return None
    return prune_empty(
        {
            "id": file.get("id"),
            "name": file.get("name") or file.get("title"),
            "mimetype": file.get("mimetype"),
            "filetype": file.get("filetype"),
            "size": file.get("size"),
            "permalink": file.get("permalink"),
        }
    )


def compact_slack_attachment(attachment: Any) -> dict[str, Any] | None:
    if not isinstance(attachment, dict):
        return None
    return prune_empty(
        {
            "title": attachment.get("title"),
            "text": truncate_text(attachment.get("text")),
            "author_name": attachment.get("author_name"),
        }
    )


def compact_slack_reaction(reaction: Any) -> dict[str, Any] | None:
    if not isinstance(reaction, dict):
        return None
    return prune_empty({"name": reaction.get("name"), "count": reaction.get("count")})


def compact_slack_message(message: dict[str, Any]) -> dict[str, Any]:
    files = [compact_slack_file(file) for file in (message.get("files") or []) if isinstance(file, dict)]
    attachments = [
        compact_slack_attachment(attachment)
        for attachment in (message.get("attachments") or [])
        if isinstance(attachment, dict)
    ]
    reactions = [
        compact_slack_reaction(reaction) for reaction in (message.get("reactions") or []) if isinstance(reaction, dict)
    ]
    return prune_empty(
        {
            "ts": message.get("ts"),
            "thread_ts": message.get("thread_ts"),
            "text": truncate_text(message.get("text")),
            "user": message.get("user"),
            "subtype": message.get("subtype"),
            "bot_id": message.get("bot_id"),
            "parent_user_id": message.get("parent_user_id"),
            "reply_count": message.get("reply_count"),
            "latest_reply": message.get("latest_reply"),
            "files": files,
            "attachments": attachments,
            "reactions": reactions,
        }
    )


def compact_slack_messages(messages: list[Any], *, field_name: str, tool_name: str) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            raise ToolError(f"{field_name}[] response is malformed", tool_name=tool_name)
        compacted.append(compact_slack_message(message))
    return compacted


def validate_scheduled_at(value: str, *, tool_name: str) -> str:
    if not value:
        raise ToolError(
            "scheduled_at must be a non-empty ISO 8601 datetime",
            tool_name=tool_name,
        )

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ToolError(
            "scheduled_at must be a valid ISO 8601 datetime",
            tool_name=tool_name,
        ) from exc

    if parsed.tzinfo is None:
        raise ToolError(
            "scheduled_at must include a timezone offset or Z",
            tool_name=tool_name,
        )

    now = datetime.now(timezone.utc)
    parsed_utc = parsed.astimezone(timezone.utc)
    if parsed_utc <= now:
        raise ToolError(
            "scheduled_at must be in the future",
            tool_name=tool_name,
        )

    return parsed_utc.isoformat().replace("+00:00", "Z")


def validate_conversation_type(value: Any, *, tool_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError("Slack conversations response is missing conversation_type", tool_name=tool_name)
    if value != value.strip():
        raise ToolError("Slack conversations response has whitespace around conversation_type", tool_name=tool_name)
    if value not in SLACK_CONVERSATION_TYPES:
        raise ToolError(f"Slack conversations response has unsupported conversation_type: {value}", tool_name=tool_name)
    return value
