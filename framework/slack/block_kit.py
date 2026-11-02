from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import re
from typing import Any

from config.settings import settings
from framework.slack.mrkdwn import apply_slack_broad_mention_policy

MAX_SLACK_BLOCKS = 50

_DISPLAY_BLOCK_TYPES = frozenset(
    {
        "context",
        "divider",
        "header",
        "image",
        "rich_text",
        "section",
    }
)
_INTERACTIVE_ELEMENT_TYPES = frozenset(
    {
        "button",
        "channels_select",
        "checkboxes",
        "conversations_select",
        "datepicker",
        "datetimepicker",
        "email_text_input",
        "external_select",
        "multi_channels_select",
        "multi_conversations_select",
        "multi_external_select",
        "multi_static_select",
        "multi_users_select",
        "number_input",
        "overflow",
        "plain_text_input",
        "radio_buttons",
        "static_select",
        "timepicker",
        "url_text_input",
        "users_select",
        "workflow_button",
    }
)
_EXPLICIT_FENCE_LANGS = frozenset(
    {
        "agentflow-slack-block-kit",
        "slack-block-kit",
        "slack-blocks",
        "slack_block_kit",
        "slack_blocks",
    }
)
_SLACK_BLOCK_TAG_RE = re.compile(
    r"<slack-block-kit>\s*(?P<payload>.*?)\s*</slack-block-kit>",
    flags=re.DOTALL | re.IGNORECASE,
)
_FENCED_BLOCK_RE = re.compile(
    r"```(?P<lang>[A-Za-z0-9_-]*)[^\n]*\n(?P<payload>.*?)\n```",
    flags=re.DOTALL,
)
_POSSIBLE_BLOCK_PAYLOAD_PREFIXES = (
    "<slack-block-kit",
    "```agentflow-slack-block-kit",
    "```slack-block-kit",
    "```slack-blocks",
    "```slack_block_kit",
    "```slack_blocks",
    "```json",
    "```\n",
    "{",
    "[",
)
_EXPLICIT_BLOCK_PAYLOAD_PREFIXES = (
    "<slack-block-kit",
    "```agentflow-slack-block-kit",
    "```slack-block-kit",
    "```slack-blocks",
    "```slack_block_kit",
    "```slack_blocks",
)
_AMBIGUOUS_BLOCK_PAYLOAD_PREFIXES = (
    "```json",
    "```\n",
    "{",
    "[",
)
DEFAULT_BLOCK_KIT_AMBIGUOUS_PREFIX_MAX_CHARS = 400


@dataclass(frozen=True)
class SlackBlockKitPayload:
    fallback_text: str
    blocks: list[dict[str, Any]]


@dataclass(frozen=True)
class SlackRenderedResponse:
    markdown_text: str
    fallback_text: str
    blocks: list[dict[str, Any]] | None = None

    @property
    def has_blocks(self) -> bool:
        return bool(self.blocks)


def markdown_text_block(text: str) -> dict[str, str]:
    """Render agent Markdown with Slack's native formatter and mention policy."""
    return {
        "type": "markdown",
        "text": apply_slack_broad_mention_policy(text, policy=settings.SLACK_BROAD_MENTION_POLICY),
    }


def could_be_slack_block_kit_payload_prefix(text: str) -> bool:
    """Return True while a streamed prefix could still become a renderable Block Kit payload."""
    stripped = text.lstrip()
    if not stripped:
        return True
    lower = stripped.lower()
    return any(prefix.startswith(lower) or lower.startswith(prefix) for prefix in _POSSIBLE_BLOCK_PAYLOAD_PREFIXES)


def should_buffer_slack_block_kit_payload_prefix(
    text: str,
    *,
    max_ambiguous_chars: int = DEFAULT_BLOCK_KIT_AMBIGUOUS_PREFIX_MAX_CHARS,
) -> bool:
    """Return True while Slack rendering is still worth delaying normal text streaming."""
    stripped = text.lstrip()
    if not stripped:
        return True
    lower = stripped.lower()
    if _matches_any_prefix(lower, _EXPLICIT_BLOCK_PAYLOAD_PREFIXES):
        return True
    if len(stripped) > max_ambiguous_chars:
        return False
    return _matches_any_prefix(lower, _AMBIGUOUS_BLOCK_PAYLOAD_PREFIXES)


def render_slack_response(text: str) -> SlackRenderedResponse:
    """Render Slack-specific payload markers into Block Kit while preserving normal markdown output."""
    payload_match = _extract_explicit_payload(text)
    if payload_match is not None:
        before, payload_source, after = payload_match
        payload = parse_slack_block_kit_payload(payload_source)
        if payload is not None:
            markdown_text = _join_markdown_parts(before, after)
            return SlackRenderedResponse(
                markdown_text=markdown_text,
                fallback_text=payload.fallback_text,
                blocks=payload.blocks,
            )

    pure_payload = _extract_pure_payload_source(text)
    if pure_payload is not None:
        payload = parse_slack_block_kit_payload(pure_payload)
        if payload is not None:
            return SlackRenderedResponse(
                markdown_text="",
                fallback_text=payload.fallback_text,
                blocks=payload.blocks,
            )

    stripped = text.strip()
    return SlackRenderedResponse(markdown_text=text, fallback_text=stripped or "AgentFlow response", blocks=None)


def _matches_any_prefix(text: str, prefixes: Sequence[str]) -> bool:
    return any(prefix.startswith(text) or text.startswith(prefix) for prefix in prefixes if text and prefix)


def parse_slack_block_kit_payload(source: str) -> SlackBlockKitPayload | None:
    """Parse and validate a display-only Slack Block Kit payload."""
    try:
        decoded = json.loads(source)
    except json.JSONDecodeError:
        return None

    fallback_text: str | None = None
    raw_blocks: Any
    if isinstance(decoded, Mapping):
        raw_blocks = decoded.get("blocks")
        text_value = decoded.get("text")
        if isinstance(text_value, str):
            fallback_text = text_value.strip()
    elif isinstance(decoded, list):
        raw_blocks = decoded
    else:
        return None

    blocks = _normalize_blocks(raw_blocks)
    if blocks is None:
        return None
    if not fallback_text:
        fallback_text = _fallback_text_from_blocks(blocks)
    if not fallback_text:
        fallback_text = "AgentFlow response"
    return SlackBlockKitPayload(
        fallback_text=apply_slack_broad_mention_policy(fallback_text, policy=settings.SLACK_BROAD_MENTION_POLICY),
        blocks=blocks,
    )


def _extract_explicit_payload(text: str) -> tuple[str, str, str] | None:
    tag_match = _SLACK_BLOCK_TAG_RE.search(text)
    if tag_match is not None:
        return text[: tag_match.start()], tag_match.group("payload"), text[tag_match.end() :]

    for match in _FENCED_BLOCK_RE.finditer(text):
        lang = match.group("lang").lower()
        if lang in _EXPLICIT_FENCE_LANGS:
            return text[: match.start()], match.group("payload"), text[match.end() :]
    return None


def _extract_pure_payload_source(text: str) -> str | None:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("{") or stripped.startswith("["):
        return stripped

    match = _FENCED_BLOCK_RE.fullmatch(stripped)
    if match is None:
        return None
    lang = match.group("lang").lower()
    if lang not in {"", "json", *_EXPLICIT_FENCE_LANGS}:
        return None
    return match.group("payload")


def _normalize_blocks(raw_blocks: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_blocks, list) or not raw_blocks or len(raw_blocks) > MAX_SLACK_BLOCKS:
        return None

    blocks: list[dict[str, Any]] = []
    for raw_block in raw_blocks:
        if not isinstance(raw_block, Mapping):
            return None
        block_type = raw_block.get("type")
        if block_type not in _DISPLAY_BLOCK_TYPES:
            return None
        if _contains_interactive_element(raw_block):
            return None
        normalized = _normalize_json_value(raw_block)
        if not isinstance(normalized, dict):
            return None
        blocks.append(normalized)
    return blocks


def _contains_interactive_element(value: Any) -> bool:
    if isinstance(value, Mapping):
        element_type = value.get("type")
        if element_type in _INTERACTIVE_ELEMENT_TYPES:
            return True
        return any(_contains_interactive_element(child_value) for child_value in value.values())
    if isinstance(value, list):
        return any(_contains_interactive_element(item) for item in value)
    return False


def _normalize_json_value(value: Any, *, key: str | None = None) -> Any:
    if isinstance(value, str):
        if key == "text":
            return apply_slack_broad_mention_policy(value, policy=settings.SLACK_BROAD_MENTION_POLICY)
        return value
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_normalize_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {
            str(child_key): _normalize_json_value(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    return value


def _fallback_text_from_blocks(blocks: Sequence[Mapping[str, Any]]) -> str:
    parts: list[str] = []
    for block in blocks:
        _collect_text_values(block, parts)
        if len(" ".join(parts)) >= 300:
            break
    return " ".join(part.strip() for part in parts if part.strip())[:300].strip()


def _collect_text_values(value: Any, parts: list[str]) -> None:
    if isinstance(value, Mapping):
        text = value.get("text")
        if isinstance(text, str):
            parts.append(text)
        for child_value in value.values():
            _collect_text_values(child_value, parts)
    elif isinstance(value, list):
        for item in value:
            _collect_text_values(item, parts)


def _join_markdown_parts(before: str, after: str) -> str:
    parts = [part.strip() for part in (before, after) if part.strip()]
    return "\n\n".join(parts)
