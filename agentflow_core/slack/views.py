"""Code-owned Slack modal submissions, answered inline inside Slack's 3-second response window.

A view action (``register_slack_view_action``) opens a modal; Core stamps the originating button click into the view's
``private_metadata`` so the ``view_submission`` handler registered for its ``callback_id`` runs against the same
bot-owned thread and linked user that opened it.
"""

from collections.abc import Awaitable, Callable, Iterator, Mapping
import contextlib
from dataclasses import dataclass
import json
import re
from typing import Annotated, Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from slack_sdk.web.async_client import AsyncWebClient

from agentflow_core.slack.actions import SlackId, SlackMessageAction, is_slack_view_action

_CALLBACK_ID = re.compile(r"[a-z][a-z0-9_.:-]{0,254}")
_PRIVATE_METADATA_MAX_LENGTH = 3000
# Slack closes a view_submission or trigger_id after 3 seconds; keep room for the HTTP round trip.
SLACK_INLINE_RESPONSE_SECONDS = 2.5


class SlackViewSubmission(BaseModel):
    """One submitted modal: its ``callback_id`` and the input state Slack reports per block and action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    callback_id: Annotated[str, Field(strict=True, pattern=_CALLBACK_ID.pattern)]
    view_id: SlackId
    team_id: SlackId
    user_id: SlackId
    values: dict[str, dict[str, dict[str, Any]]]


class SlackViewResponse(BaseModel):
    """Slack's answer to a submission. Returning ``None`` from a handler closes the modal instead."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    response_action: Literal["errors", "update", "push", "clear"]
    errors: dict[Annotated[str, Field(min_length=1)], Annotated[str, Field(min_length=1)]] | None = None
    view: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _exact_shape(self) -> "SlackViewResponse":
        if (self.response_action == "errors") != bool(self.errors):
            raise ValueError("errors is required for, and only for, response_action='errors'.")
        if (self.response_action in {"update", "push"}) != (self.view is not None):
            raise ValueError("view is required for, and only for, response_action 'update' or 'push'.")
        return self


@dataclass(frozen=True)
class SlackViewSubmissionContext:
    """Authorized, bot-bound conversation supplied to an extension's view_submission handler."""

    tenant_id: str
    bot_id: uuid.UUID
    principal_id: str
    conversation_id: str
    action: SlackMessageAction
    submission: SlackViewSubmission
    slack_client: AsyncWebClient


SlackViewSubmissionHandler = Callable[[SlackViewSubmissionContext], Awaitable[SlackViewResponse | None]]
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_submission_handlers: dict[str, SlackViewSubmissionHandler] = {}


@contextlib.contextmanager
def isolated_slack_views_for_testing() -> Iterator[None]:
    """Run with an empty submission registry, then restore the handlers registered before."""
    saved = dict(_submission_handlers)
    _submission_handlers.clear()
    try:
        yield
    finally:
        _submission_handlers.clear()
        _submission_handlers.update(saved)


def register_slack_view_submission(callback_id: str, handler: SlackViewSubmissionHandler) -> None:
    """Register the handler for modals opened with this exact ``callback_id``.

    It runs inline as the linked user, after the opening button's checks pass again, and must answer within Slack's
    3-second window. Return ``None`` to close the modal or a ``SlackViewResponse`` (for example per-block errors).
    """
    if not isinstance(callback_id, str) or _CALLBACK_ID.fullmatch(callback_id) is None:
        raise ValueError("Slack view callback IDs must be exact lowercase names of at most 255 characters.")
    if not callable(handler):
        raise ValueError("A registered Slack view submission needs a handler.")
    if callback_id in _submission_handlers and _submission_handlers[callback_id] is not handler:
        raise ValueError(f"Slack view callback {callback_id!r} already has a handler.")
    _submission_handlers[callback_id] = handler


def get_slack_view_submission_handler(callback_id: str) -> SlackViewSubmissionHandler:
    return _submission_handlers[callback_id]


def registered_slack_view_callback_ids() -> tuple[str, ...]:
    """Return the startup-registered callback IDs for a Socket Mode listener."""
    return tuple(_submission_handlers)


def bind_view(view: Mapping[str, Any], action: SlackMessageAction) -> dict[str, Any]:
    """Return an extension's modal with the opening click stamped in; reject a view no handler can submit."""
    if not isinstance(view, Mapping) or view.get("type") != "modal":
        raise ValueError("A Slack view action must return a view of type 'modal'.")
    callback_id = view.get("callback_id")
    if not isinstance(callback_id, str) or callback_id not in _submission_handlers:
        raise ValueError("A Slack modal's callback_id must have a registered view submission handler.")
    if "private_metadata" in view:
        raise ValueError("AgentFlow owns a Slack modal's private_metadata; carry state in the button value.")
    metadata = json.dumps(action.model_dump(), separators=(",", ":"), sort_keys=True)
    if len(metadata) > _PRIVATE_METADATA_MAX_LENGTH:
        raise ValueError("The opening Slack button is too large to bind to a modal.")
    return {**view, "private_metadata": metadata}


def view_acknowledgement(response: SlackViewResponse | None, action: SlackMessageAction) -> dict[str, Any]:
    """Translate a handler's answer into Slack's ``view_submission`` acknowledgement body."""
    if response is None:
        return {}
    if response.response_action == "errors":
        return {"response_action": "errors", "errors": dict(response.errors or {})}
    if response.view is not None:
        return {"response_action": response.response_action, "view": bind_view(response.view, action)}
    return {"response_action": "clear"}


def normalize_view_submission(payload: Mapping[str, Any]) -> tuple[SlackViewSubmission, SlackMessageAction] | None:
    """Accept a submission of a modal Core opened for a registered view action and registered callback."""
    if payload.get("type") != "view_submission":
        return None
    team, user, view = payload.get("team"), payload.get("user"), payload.get("view")
    if not isinstance(team, dict) or not isinstance(user, dict) or not isinstance(view, dict):
        return None
    callback_id, metadata, state = view.get("callback_id"), view.get("private_metadata"), view.get("state")
    if not isinstance(callback_id, str) or callback_id not in _submission_handlers:
        return None
    if not isinstance(metadata, str) or not isinstance(state, dict):
        return None
    try:
        action = SlackMessageAction.model_validate(json.loads(metadata))
        submission = SlackViewSubmission.model_validate(
            {
                "callback_id": callback_id,
                "view_id": view.get("id"),
                "team_id": team.get("id"),
                "user_id": user.get("id"),
                "values": state.get("values"),
            }
        )
    except (ValueError, ValidationError):
        return None
    if not is_slack_view_action(action.action_id):
        return None
    if (action.team_id, action.user_id) != (submission.team_id, submission.user_id):
        return None
    return submission, action
