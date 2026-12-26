"""Code-owned message button handlers, executed after Slack installation and user checks.

A queued action runs on the durable Slack job; a view action opens a modal inline, inside Slack's trigger window.
"""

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
SlackViewOpener = Callable[[SlackActionContext], Awaitable[Mapping[str, Any] | None]]
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_handlers: dict[str, SlackActionHandler] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_view_openers: dict[str, SlackViewOpener] = {}
_ACTION_ID = re.compile(r"[a-z][a-z0-9_.:-]{0,254}")
_TRIGGER_ID = re.compile(r"[A-Za-z0-9.]{1,255}")


@contextlib.contextmanager
def isolated_slack_actions_for_testing() -> Iterator[None]:
    """Run with empty action registries, then restore the handlers registered before."""
    saved, saved_openers = dict(_handlers), dict(_view_openers)
    _handlers.clear()
    _view_openers.clear()
    try:
        yield
    finally:
        _handlers.clear()
        _handlers.update(saved)
        _view_openers.clear()
        _view_openers.update(saved_openers)


def _check_action_id(action_id: str, handler: object, *, registered: Mapping[str, object]) -> None:
    if not isinstance(action_id, str) or _ACTION_ID.fullmatch(action_id) is None:
        raise ValueError("Slack action IDs must be exact lowercase names of at most 255 characters.")
    if action_id == "slack_regenerate" or not callable(handler):
        raise ValueError("A registered Slack action needs a handler and cannot replace Regenerate.")
    if (action_id in _handlers or action_id in _view_openers) and registered.get(action_id) is not handler:
        raise ValueError(f"Slack action {action_id!r} already has a handler.")


def register_slack_action(action_id: str, handler: SlackActionHandler) -> None:
    """Register an exact action ID. A returned prompt continues the same agent conversation."""
    _check_action_id(action_id, handler, registered=_handlers)
    _handlers[action_id] = handler


def register_slack_view_action(action_id: str, opener: SlackViewOpener) -> None:
    """Register a button that opens a modal: Core calls ``opener`` inline and opens the view it returns.

    The opener runs inside Slack's 3-second trigger window after the same checks as a queued button, so it must only
    read what it needs to build the view. It returns a ``modal`` view whose ``callback_id`` is registered with
    ``register_slack_view_submission``, or ``None`` to open nothing. Core owns the view's ``private_metadata``.
    """
    _check_action_id(action_id, opener, registered=_view_openers)
    _view_openers[action_id] = opener


def get_slack_action_handler(action_id: str) -> SlackActionHandler:
    """Resolve again at execution so a removed contribution cannot keep running queued work."""
    return _handlers[action_id]


def get_slack_view_opener(action_id: str) -> SlackViewOpener:
    return _view_openers[action_id]


def is_slack_view_action(action_id: str) -> bool:
    return action_id in _view_openers


def registered_slack_action_ids() -> tuple[str, ...]:
    """Return the startup-registered queued action IDs for a Socket Mode listener."""
    return tuple(_handlers)


def registered_slack_view_action_ids() -> tuple[str, ...]:
    """Return the startup-registered view action IDs for a Socket Mode listener."""
    return tuple(_view_openers)


def normalize_registered_action(payload: Mapping[str, Any]) -> SlackMessageAction | None:
    """Accept one registered message button and reject malformed or conflicting routes."""
    return _message_action(payload, registered=_handlers)


def normalize_view_action(payload: Mapping[str, Any]) -> tuple[SlackMessageAction, str] | None:
    """Accept one registered view button with its short-lived ``trigger_id``, which never reaches a queued job."""
    action = _message_action(payload, registered=_view_openers)
    trigger_id = payload.get("trigger_id")
    if action is None or not isinstance(trigger_id, str) or _TRIGGER_ID.fullmatch(trigger_id) is None:
        return None
    return action, trigger_id


def _message_action(payload: Mapping[str, Any], *, registered: Mapping[str, object]) -> SlackMessageAction | None:
    if payload.get("type") != "block_actions":
        return None
    actions = payload.get("actions")
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return None
    action = actions[0]
    action_id = action.get("action_id")
    if not isinstance(action_id, str) or action_id not in registered or action.get("type") != "button":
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
