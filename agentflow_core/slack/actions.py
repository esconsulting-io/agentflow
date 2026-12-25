"""Code-owned message button handlers, executed after Slack installation and user checks."""

from collections.abc import Awaitable, Callable, Iterator, Mapping
import contextlib
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Annotated, Any
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from slack_sdk.web.async_client import AsyncWebClient

from agentflow_core.slack.events import SlackTurn, slack_message_id, slack_origin_id

SlackId = Annotated[str, Field(strict=True, pattern=r"^[A-Z][A-Z0-9]{1,30}$")]
SlackTimestamp = Annotated[str, Field(strict=True, pattern=r"^[0-9]{1,12}\.[0-9]{1,9}$")]


class SlackMessageAction(BaseModel):
    """One exact button click; routing comes from Slack's message, never the button value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action_id: str
    team_id: SlackId
    channel_id: SlackId
    thread_ts: SlackTimestamp
    message_ts: SlackTimestamp
    action_ts: SlackTimestamp
    user_id: SlackId
    message_author_id: SlackId
    value: Annotated[str, Field(strict=True, min_length=1, max_length=2000)]

    @property
    def delivery_id(self) -> str:
        """Keep Slack retries identical and distinct clicks separate, including out-of-order clicks."""
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()

    def to_turn(self, text: str) -> SlackTurn:
        """Continue this button's existing conversation through the normal runtime."""
        return SlackTurn(
            route="block_action",
            team_id=self.team_id,
            channel_id=self.channel_id,
            thread_ts=self.thread_ts,
            message_ts=self.message_ts,
            event_ts=self.action_ts,
            user_id=self.user_id,
            text=text,
            message_id=slack_message_id(team_id=self.team_id, channel_id=self.channel_id, message_ts=self.delivery_id),
            origin_id=slack_origin_id(team_id=self.team_id, channel_id=self.channel_id, thread_ts=self.thread_ts),
            origin_metadata={"source": "slack", "route": "block_action", **self.model_dump(exclude={"value"})},
            context_refs=[],
            raw_event={},
            raw_payload={},
            event_id=self.delivery_id,
        )


@dataclass(frozen=True)
class SlackActionContext:
    """Authorized, bot-bound conversation supplied to an extension's button handler."""

    tenant_id: str
    bot_id: uuid.UUID
    principal_id: str
    conversation_id: str
    action: SlackMessageAction
    slack_client: AsyncWebClient


SlackActionHandler = Callable[[SlackActionContext], Awaitable[str | None]]
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_handlers: dict[str, SlackActionHandler] = {}


@contextlib.contextmanager
def isolated_slack_actions_for_testing() -> Iterator[None]:
    """Run with an empty action registry, then restore the handlers registered before."""
    saved = dict(_handlers)
    _handlers.clear()
    try:
        yield
    finally:
        _handlers.clear()
        _handlers.update(saved)


def register_slack_action(action_id: str, handler: SlackActionHandler) -> None:
    """Register an exact action ID. A returned prompt continues the same agent conversation."""
    if not isinstance(action_id, str) or re.fullmatch(r"[a-z][a-z0-9_.:-]{0,254}", action_id) is None:
        raise ValueError("Slack action IDs must be exact lowercase names of at most 255 characters.")
    if action_id == "slack_regenerate" or not callable(handler):
        raise ValueError("A registered Slack action needs a handler and cannot replace Regenerate.")
    if action_id in _handlers and _handlers[action_id] is not handler:
        raise ValueError(f"Slack action {action_id!r} already has a handler.")
    _handlers[action_id] = handler


def get_slack_action_handler(action_id: str) -> SlackActionHandler:
    """Resolve again at execution so a removed contribution cannot keep running queued work."""
    return _handlers[action_id]


def registered_slack_action_ids() -> tuple[str, ...]:
    """Return the startup-registered IDs for a Socket Mode listener."""
    return tuple(_handlers)


def normalize_registered_action(payload: Mapping[str, Any]) -> SlackMessageAction | None:
    """Accept one registered message button and reject malformed or conflicting routes."""
    if payload.get("type") != "block_actions":
        return None
    actions = payload.get("actions")
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return None
    action = actions[0]
    action_id = action.get("action_id")
    if not isinstance(action_id, str) or action_id not in _handlers or action.get("type") != "button":
        return None
    objects: list[dict[str, Any]] = []
    for name in ("team", "user", "channel", "container", "message"):
        value = payload.get(name)
        if not isinstance(value, dict):
            return None
        objects.append(value)
    team, user, channel, container, message = objects
    if channel.get("id") != container.get("channel_id") or message.get("ts") != container.get("message_ts"):
        return None
    try:
        return SlackMessageAction.model_validate(
            {
                "action_id": action_id,
                "team_id": team.get("id"),
                "user_id": user.get("id"),
                "channel_id": channel.get("id"),
                "thread_ts": message.get("thread_ts", message.get("ts")),
                "message_ts": message.get("ts"),
                "message_author_id": message.get("user"),
                "action_ts": action.get("action_ts"),
                "value": action.get("value"),
            }
        )
    except ValidationError:
        return None
