"""Slack mrkdwn mention parsing and rendering helpers."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape, unescape
import re
from typing import Any, Literal

SlackMentionKind = Literal["user", "channel", "usergroup", "special"]

BROAD_SPECIAL_MENTIONS = frozenset({"here", "channel", "everyone"})

_MRKDWN_TAG_RE = re.compile(r"<([^<>]+)>")
_USER_RE = re.compile(r"^@(?P<id>[A-Z0-9][A-Z0-9._-]*)(?:\|(?P<label>[^<>|]+))?$")
_CHANNEL_RE = re.compile(r"^#(?P<id>[A-Z0-9][A-Z0-9._-]*)(?:\|(?P<label>[^<>|]+))?$")
_USERGROUP_RE = re.compile(r"^!subteam\^(?P<id>[A-Z0-9][A-Z0-9._-]*)(?:\|(?P<label>[^<>|]+))?$")
_SPECIAL_RE = re.compile(r"^!(?P<id>[a-z][a-z0-9_-]*)(?:\|(?P<label>[^<>|]+))?$", re.IGNORECASE)


class SlackBroadMentionBlockedError(ValueError):
    """Raised when mrkdwn contains or renders a broad broadcast mention."""


@dataclass(frozen=True, slots=True)
class SlackMention:
    kind: SlackMentionKind
    id: str
    label: str | None = None
    raw: str | None = None
    start: int | None = None
    end: int | None = None


def _clean_label(value: str | None) -> str | None:
    if value is None:
        return None
    label = unescape(value).strip()
    return label or None


def _clean_id(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Slack mention id cannot be empty")
    if cleaned != value or any(ch in cleaned for ch in "<>|"):
        raise ValueError("Slack mention id contains invalid mrkdwn characters")
    return cleaned


def _ensure_broad_mentions_allowed(mention: SlackMention, *, allow_broad_mentions: bool) -> None:
    if mention.kind == "special" and mention.id.lower() in BROAD_SPECIAL_MENTIONS and not allow_broad_mentions:
        raise SlackBroadMentionBlockedError(f"Slack broadcast mention <!{mention.id.lower()}> is blocked by default")


def _parse_tag(raw: str, *, start: int, end: int) -> SlackMention | None:
    for kind, pattern in (
        ("user", _USER_RE),
        ("channel", _CHANNEL_RE),
        ("usergroup", _USERGROUP_RE),
        ("special", _SPECIAL_RE),
    ):
        match = pattern.match(raw)
        if match is None:
            continue
        mention_id = match.group("id")
        if kind == "special":
            mention_id = mention_id.lower()
        return SlackMention(
            kind=kind,  # type: ignore[arg-type]
            id=mention_id,
            label=_clean_label(match.groupdict().get("label")),
            raw=f"<{raw}>",
            start=start,
            end=end,
        )
    return None


def parse_slack_mrkdwn_mentions(text: str, *, allow_broad_mentions: bool = False) -> list[SlackMention]:
    """Parse Slack user, channel, usergroup, and special mrkdwn mentions.

    Link tags such as ``<https://example.com|label>`` are intentionally ignored.
    Broadcast mentions (``<!here>``, ``<!channel>``, ``<!everyone>``) raise by
    default so inbound text cannot be blindly re-rendered into a Slack broadcast.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")

    mentions: list[SlackMention] = []
    for match in _MRKDWN_TAG_RE.finditer(text):
        mention = _parse_tag(match.group(1), start=match.start(), end=match.end())
        if mention is None:
            continue
        _ensure_broad_mentions_allowed(mention, allow_broad_mentions=allow_broad_mentions)
        mentions.append(mention)
    return mentions


def escape_slack_broad_mentions(text: str) -> str:
    """Render Slack broadcast tags as literal text while preserving other mrkdwn."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")

    def replace(match: re.Match[str]) -> str:
        mention = _parse_tag(match.group(1), start=match.start(), end=match.end())
        if mention and mention.kind == "special" and mention.id.lower() in BROAD_SPECIAL_MENTIONS:
            return escape(match.group(0), quote=False)
        return match.group(0)

    return _MRKDWN_TAG_RE.sub(replace, text)


def apply_slack_broad_mention_policy(text: str, *, policy: str | None) -> str:
    """Apply the configured outbound broad-mention policy to Slack mrkdwn text."""
    normalized = (policy or "block").strip().lower()
    if normalized == "allow":
        return text
    return escape_slack_broad_mentions(text)


def _render_label(label: str | None) -> str:
    if label is None:
        return ""
    cleaned = label.strip()
    if not cleaned:
        return ""
    if "|" in cleaned:
        raise ValueError("Slack mention label cannot contain '|'")
    return f"|{escape(cleaned, quote=False)}"


def _coerce_mention(value: SlackMention | dict[str, Any]) -> SlackMention:
    if isinstance(value, SlackMention):
        return value
    if not isinstance(value, dict):
        raise TypeError("mention must be a SlackMention or dict")
    return SlackMention(
        kind=value["kind"],
        id=str(value["id"]),
        label=value.get("label"),
    )


def render_slack_mention(
    mention: SlackMention | dict[str, Any],
    *,
    allow_broad_mentions: bool = False,
) -> str:
    """Render a structured Slack mention into mrkdwn.

    Broad special mentions are blocked by default. Pass
    ``allow_broad_mentions=True`` only for explicitly user-approved broadcasts.
    """
    coerced = _coerce_mention(mention)
    mention_id = _clean_id(coerced.id.lower() if coerced.kind == "special" else coerced.id)
    safe = SlackMention(kind=coerced.kind, id=mention_id, label=coerced.label)
    _ensure_broad_mentions_allowed(safe, allow_broad_mentions=allow_broad_mentions)

    label = _render_label(safe.label)
    if safe.kind == "user":
        return f"<@{mention_id}{label}>"
    if safe.kind == "channel":
        return f"<#{mention_id}{label}>"
    if safe.kind == "usergroup":
        return f"<!subteam^{mention_id}{label}>"
    if safe.kind == "special":
        return f"<!{mention_id}{label}>"
    raise ValueError(f"Unsupported Slack mention kind: {safe.kind}")
