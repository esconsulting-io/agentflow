from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import re
from typing import Any, Literal
import uuid

SlackRoute = Literal[
    "block_action",
    "slash_command",
    "message.im",
    "message.thread",
    "app_mention",
    "assistant_thread_started",
    "assistant_thread_context_changed",
]

SLACK_THREAD_REF_SYSTEM = "slack_thread"
SLACK_THREAD_REF_TYPE = "thread"
SLACK_THREAD_GRANT_SOURCE = "slack_thread"
_SLACK_THREAD_REF_ID_RE = re.compile(r"([TE][A-Z0-9]{1,63}):([CDG][A-Z0-9]{1,63}):([0-9]{1,20}\.[0-9]{1,20})")

_IGNORED_MESSAGE_SUBTYPES = frozenset(
    {
        "bot_message",
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
    }
)


def _strip_leading_slack_mentions(text: str) -> str:
    cursor = 0
    length = len(text)
    while True:
        while cursor < length and text[cursor].isspace():
            cursor += 1
        if not text.startswith("<@", cursor):
            return text[cursor:]

        end = text.find(">", cursor + 2)
        if end == -1:
            return text[cursor:]
        mention_body = text[cursor + 2 : end]
        user_id = mention_body.split("|", 1)[0]
        if not user_id or any(not (char.isupper() or char.isdigit()) for char in user_id):
            return text[cursor:]
        cursor = end + 1


@dataclass(frozen=True)
class SlackAssistantContext:
    """Slack assistant active context captured from assistant thread lifecycle events."""

    channel_id: str
    team_id: str | None = None
    enterprise_id: str | None = None

    def to_metadata(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in {
                "channel_id": self.channel_id,
                "team_id": self.team_id,
                "enterprise_id": self.enterprise_id,
            }.items()
            if value is not None
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> SlackAssistantContext | None:
        if not isinstance(value, Mapping):
            return None
        channel_id = _first_string(value.get("channel_id"), value.get("channel"))
        if not channel_id:
            return None
        return cls(
            channel_id=channel_id,
            team_id=_first_string(value.get("team_id"), value.get("team")),
            enterprise_id=_first_string(value.get("enterprise_id"), value.get("enterprise")),
        )


@dataclass(frozen=True)
class SlackTurn:
    """Normalized Slack event shape consumed by the standalone Slack worker."""

    route: SlackRoute
    team_id: str
    channel_id: str
    thread_ts: str | None
    message_ts: str
    event_ts: str
    text: str
    message_id: str
    origin_id: str
    origin_metadata: dict[str, Any]
    context_refs: list[dict[str, Any]]
    raw_event: Mapping[str, Any] = field(repr=False, compare=False)
    raw_payload: Mapping[str, Any] = field(repr=False, compare=False)
    user_id: str | None = None
    enterprise_id: str | None = None
    event_id: str | None = None
    bot_id: str | None = None
    file_ids: tuple[str, ...] = ()
    assistant_context: SlackAssistantContext | None = None
    assistant_context_candidate: SlackAssistantContext | None = None


def normalize_slack_event(envelope: Mapping[str, Any]) -> SlackTurn | None:
    """Normalize a Socket Mode envelope or Events API payload into a SlackTurn.

    Routes cover direct messages, mentions, channel-thread replies and assistant lifecycle events.
    Channel-thread replies still require a bot-owned binding before execution.
    """
    payload = _payload_from_envelope(envelope)
    event = payload.get("event") if isinstance(payload.get("event"), Mapping) else payload
    if not isinstance(event, Mapping):
        return None

    route = _resolve_route(event)
    if route is None:
        return None

    channel_id = _resolve_channel_id(event)
    thread_ts = _resolve_thread_ts(event)
    message_ts = _resolve_message_ts(event, thread_ts)
    if not channel_id or not thread_ts or not message_ts:
        return None

    team_id = _resolve_team_id(payload, event)
    if team_id is None:
        return None
    enterprise_id = _first_string(
        event.get("enterprise"),
        event.get("enterprise_id"),
        payload.get("enterprise_id"),
        _first_authorization_value(payload, "enterprise_id"),
    )
    event_ts = _first_string(event.get("event_ts"), payload.get("event_time"), message_ts) or message_ts
    user_id = _first_string(event.get("user"), event.get("user_id"), _assistant_thread(event).get("user_id"))
    bot_id = _first_string(event.get("bot_id"))
    text = _normalize_text(route, event.get("text"))
    file_ids = slack_file_ids(event)
    conversation_type = _conversation_type(event, channel_id)
    event_id = _first_string(payload.get("event_id"), envelope.get("envelope_id"))
    message_id = slack_message_id(team_id=team_id, channel_id=channel_id, message_ts=message_ts)
    origin_id = slack_origin_id(team_id=team_id, channel_id=channel_id, thread_ts=thread_ts)
    assistant_context = _assistant_context(event, team_id=team_id, enterprise_id=enterprise_id)

    origin_metadata = _without_none(
        {
            "source": "slack",
            "route": route,
            "team_id": team_id,
            "enterprise_id": enterprise_id,
            "channel_id": channel_id,
            "channel_type": conversation_type,
            "thread_ts": thread_ts,
            "message_ts": message_ts,
            "event_ts": event_ts,
            "event_id": event_id,
            "user_id": user_id,
            "bot_id": bot_id,
            "file_ids": list(file_ids) if file_ids else None,
        }
    )

    return SlackTurn(
        route=route,
        team_id=team_id,
        enterprise_id=enterprise_id,
        channel_id=channel_id,
        thread_ts=thread_ts,
        message_ts=message_ts,
        event_ts=event_ts,
        user_id=user_id,
        bot_id=bot_id,
        text=text,
        message_id=message_id,
        origin_id=origin_id,
        origin_metadata=origin_metadata,
        context_refs=_context_refs(
            team_id=team_id,
            channel_id=channel_id,
            conversation_type=conversation_type,
            thread_ts=thread_ts,
            message_ts=message_ts,
            file_ids=file_ids,
        ),
        raw_event=event,
        raw_payload=payload,
        event_id=event_id,
        file_ids=file_ids,
        assistant_context_candidate=assistant_context,
    )


def slack_message_id(*, team_id: str, channel_id: str, message_ts: str) -> str:
    """Return a deterministic AgentFlow message id for a Slack message/event."""
    digest = hashlib.sha256(f"{team_id}|{channel_id}|{message_ts}".encode()).hexdigest()[:32]
    return f"slack_msg_{digest}"


def regenerate_message_id(*, team_id: str, channel_id: str, user_part_id: str) -> str:
    """Return a fresh, unique AgentFlow message id in the Slack id space for a regenerate re-run.

    The id is distinct from the target user part's id so dedup cannot collide with the
    original turn; uniqueness is provided by a per-call uuid rather than a Slack timestamp.
    """
    return slack_message_id(
        team_id=team_id,
        channel_id=channel_id,
        message_ts=f"regenerate:{user_part_id}:{uuid.uuid4().hex}",
    )


def slack_origin_id(*, team_id: str, channel_id: str, thread_ts: str) -> str:
    """Return a deterministic conversation origin id for a Slack thread."""
    value = f"slack:{team_id}:{channel_id}:{thread_ts}"
    if len(value) <= 255:
        return value
    digest = hashlib.sha256(value.encode()).hexdigest()
    return f"slack_thread_{digest}"


@dataclass(frozen=True)
class SlackThreadRef:
    """The Slack thread a ``slack_thread`` context ref names."""

    team_id: str
    channel_id: str
    thread_ts: str

    @property
    def ref_id(self) -> str:
        return f"{self.team_id}:{self.channel_id}:{self.thread_ts}"


def parse_slack_thread_ref_id(ref_id: str) -> SlackThreadRef:
    """Read a ``slack_thread`` ref id ``"<team_id>:<channel_id>:<thread_ts>"``, e.g. ``T1:C1:1737677000.000100``."""
    match = _SLACK_THREAD_REF_ID_RE.fullmatch(ref_id)
    if match is None:
        raise ValueError(f"{SLACK_THREAD_REF_SYSTEM} ref_id must have the form '<team_id>:<channel_id>:<thread_ts>'")
    return SlackThreadRef(team_id=match.group(1), channel_id=match.group(2), thread_ts=match.group(3))


def _payload_from_envelope(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = envelope.get("payload")
    if isinstance(payload, Mapping):
        return payload
    return envelope


SLACK_NOTICE_METADATA = {"event_type": "agentflow_notice", "event_payload": {}}


def _is_ignorable_event(event: Mapping[str, Any]) -> bool:
    # Peer mentions use only the message event, so they cannot also start an app_mention turn.
    if _first_string(event.get("bot_id")):
        metadata = event.get("metadata")
        return not (
            event.get("type") == "message"
            and event.get("channel_type") in {"channel", "group"}
            and event.get("thread_ts") != event.get("ts")
            and _first_string(event.get("text"))
            and not (
                isinstance(metadata, Mapping) and metadata.get("event_type") == SLACK_NOTICE_METADATA["event_type"]
            )
        )
    return _first_string(event.get("subtype")) in _IGNORED_MESSAGE_SUBTYPES


def _resolve_route(event: Mapping[str, Any]) -> SlackRoute | None:
    if _is_ignorable_event(event):
        return None
    event_type = _first_string(event.get("type"))
    if event_type == "app_mention":
        return "app_mention"
    if event_type == "assistant_thread_started":
        return "assistant_thread_started"
    if event_type == "assistant_thread_context_changed":
        return "assistant_thread_context_changed"
    if event_type != "message":
        return None
    channel_type = _first_string(event.get("channel_type"))
    channel_id = _first_string(event.get("channel"))
    if channel_type == "im" or (channel_id and channel_id.startswith("D")):
        return "message.im"
    if (
        _first_string(event.get("thread_ts"))
        and _first_string(event.get("user"))
        and channel_type in {"channel", "group", "mpim"}
        and event.get("subtype") in {None, "file_share", "thread_broadcast", "bot_message"}
    ):
        return "message.thread"
    return None


def _assistant_thread(event: Mapping[str, Any]) -> Mapping[str, Any]:
    assistant_thread = event.get("assistant_thread")
    return assistant_thread if isinstance(assistant_thread, Mapping) else {}


def _assistant_context(
    event: Mapping[str, Any],
    *,
    team_id: str,
    enterprise_id: str | None,
) -> SlackAssistantContext | None:
    assistant_thread = _assistant_thread(event)
    raw_context = assistant_thread.get("context")
    if not isinstance(raw_context, Mapping):
        return None

    context = SlackAssistantContext.from_mapping(raw_context)
    if context is None:
        return None

    context_team_id = context.team_id or team_id
    if context.team_id is not None and context_team_id != team_id:
        return None
    return SlackAssistantContext(
        channel_id=context.channel_id,
        team_id=context_team_id,
        enterprise_id=context.enterprise_id or enterprise_id,
    )


def _resolve_channel_id(event: Mapping[str, Any]) -> str | None:
    assistant_thread = _assistant_thread(event)
    return _first_string(
        event.get("channel"),
        event.get("channel_id"),
        assistant_thread.get("channel_id"),
        assistant_thread.get("channel"),
    )


def _resolve_thread_ts(event: Mapping[str, Any]) -> str | None:
    assistant_thread = _assistant_thread(event)
    return _first_string(
        event.get("thread_ts"),
        assistant_thread.get("thread_ts"),
        event.get("ts"),
        event.get("event_ts"),
        assistant_thread.get("ts"),
    )


def _resolve_message_ts(event: Mapping[str, Any], thread_ts: str | None) -> str | None:
    assistant_thread = _assistant_thread(event)
    return _first_string(
        event.get("ts"),
        event.get("message_ts"),
        assistant_thread.get("thread_ts"),
        event.get("event_ts"),
        thread_ts,
    )


def _resolve_team_id(payload: Mapping[str, Any], event: Mapping[str, Any]) -> str | None:
    return _first_string(
        event.get("team"),
        event.get("team_id"),
        payload.get("team_id"),
        payload.get("team"),
        _first_authorization_value(payload, "team_id"),
    )


def _first_authorization_value(payload: Mapping[str, Any], key: str) -> Any:
    authorizations = payload.get("authorizations")
    if not isinstance(authorizations, list):
        return None
    for authorization in authorizations:
        if isinstance(authorization, Mapping) and authorization.get(key):
            return authorization[key]
    return None


def _first_string(*values: Any) -> str | None:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            if value:
                return value
            continue
        if isinstance(value, int):
            return str(value)
    return None


def _normalize_text(route: SlackRoute, raw_text: Any) -> str:
    text = raw_text if isinstance(raw_text, str) else ""
    if route == "app_mention":
        text = _strip_leading_slack_mentions(text)
    return text.strip()


def slack_file_ids(event: Mapping[str, Any]) -> tuple[str, ...]:
    ids: list[str] = []
    files = event.get("files")
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, Mapping):
                continue
            file_id = _first_string(item.get("id"))
            if file_id:
                ids.append(file_id)

    return tuple(dict.fromkeys(ids))


def _conversation_type(event: Mapping[str, Any], channel_id: str) -> str:
    channel_type = _first_string(event.get("channel_type"))
    if channel_type == "im" or channel_id.startswith("D"):
        return "direct_message"
    if channel_type in {"group", "mpim"} or channel_id.startswith("G"):
        return "private_channel"
    if channel_type == "channel" or channel_id.startswith("C"):
        return "public_channel"
    return channel_type or "channel"


def _context_refs(
    *,
    team_id: str,
    channel_id: str,
    conversation_type: str,
    thread_ts: str,
    message_ts: str,
    file_ids: tuple[str, ...],
) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    thread_ref_id = f"{team_id}:{channel_id}:{thread_ts}"
    # Slack-issued ids always form a thread ref; ids that do not name no thread the bot can read.
    if _SLACK_THREAD_REF_ID_RE.fullmatch(thread_ref_id):
        refs.append(
            {
                "ref_system": SLACK_THREAD_REF_SYSTEM,
                "ref_type": SLACK_THREAD_REF_TYPE,
                "ref_id": thread_ref_id,
                "label": "Slack thread",
                "metadata": {
                    "team_id": team_id,
                    "conversation_id": channel_id,
                    "conversation_type": conversation_type,
                    "thread_ts": thread_ts,
                    "message_ts": message_ts,
                },
            }
        )
    for file_id in file_ids:
        refs.append(
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": file_id,
                "label": file_id,
                "metadata": {
                    "team_id": team_id,
                    "conversation_id": channel_id,
                    "conversation_type": conversation_type,
                    "thread_ts": thread_ts,
                    "file_id": file_id,
                },
            }
        )
    return refs


def _without_none(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}
