"""Extract channel-thread routing keys from authenticated Teams activities."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class TeamsChannelMessage:
    tenant_id: UUID
    bot_account_id: str
    team_id: str
    channel_id: str
    root_message_id: str
    activity_id: str
    sender_id: UUID
    text: str
    mentions_bot: bool

    @property
    def thread_key(self) -> tuple[UUID, str, str, str, str]:
        return self.tenant_id, self.bot_account_id, self.team_id, self.channel_id, self.root_message_id

    def should_route(self, *, has_thread_binding: bool, thread_replies_enabled: bool) -> bool:
        return self.mentions_bot or (
            thread_replies_enabled and has_thread_binding and self.activity_id != self.root_message_id
        )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _identifier(value: Any) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and all(char.isprintable() and not char.isspace() for char in value)
    ):
        return value
    return None


def normalize_teams_channel_message(
    activity: Mapping[str, Any],
    *,
    tenant_id: UUID,
    bot_account_id: str,
) -> TeamsChannelMessage | None:
    """Normalize an SDK-authenticated activity for the selected bot installation."""
    if activity.get("type") != "message" or activity.get("channelId") != "msteams":
        return None
    if _mapping(activity.get("recipient")).get("id") != bot_account_id:
        return None
    sender = _mapping(activity.get("from"))
    sender_account_id = _identifier(sender.get("id"))
    if sender_account_id is None or sender_account_id == bot_account_id or sender.get("role") == "bot":
        return None

    channel_data = _mapping(activity.get("channelData"))
    incoming_tenant_id = _identifier(_mapping(channel_data.get("tenant")).get("id"))
    sender_id = _identifier(sender.get("aadObjectId"))
    try:
        if not incoming_tenant_id or UUID(incoming_tenant_id) != tenant_id or not sender_id:
            return None
        sender_object_id = UUID(sender_id)
    except ValueError:
        return None

    team_id = _identifier(_mapping(channel_data.get("team")).get("id"))
    channel_id = _identifier(_mapping(channel_data.get("channel")).get("id"))
    activity_id = _identifier(activity.get("id"))
    conversation_id = _identifier(_mapping(activity.get("conversation")).get("id"))
    if team_id is None or channel_id is None or activity_id is None or conversation_id is None:
        return None
    # Teams encodes the root in the conversation ID. replyToId can refer to a
    # specific reply, so it is unsuitable as the thread identity.
    conversation_channel, _, root_message = conversation_id.partition(";messageid=")
    if conversation_channel != channel_id or not root_message or ";" in root_message:
        return None

    raw_text = activity.get("text")
    if not isinstance(raw_text, str):
        return None
    text = raw_text
    mentions_bot = False
    entities = activity.get("entities")
    if isinstance(entities, list):
        for item in entities:
            entity = _mapping(item)
            if entity.get("type") != "mention" or _mapping(entity.get("mentioned")).get("id") != bot_account_id:
                continue
            mentions_bot = True
            mention_text = entity.get("text")
            if isinstance(mention_text, str) and mention_text:
                text = text.replace(mention_text, "", 1)
    text = text.strip()
    if not text:
        return None
    return TeamsChannelMessage(
        tenant_id=tenant_id,
        bot_account_id=bot_account_id,
        team_id=team_id,
        channel_id=channel_id,
        root_message_id=root_message,
        activity_id=activity_id,
        sender_id=sender_object_id,
        text=text,
        mentions_bot=mentions_bot,
    )
