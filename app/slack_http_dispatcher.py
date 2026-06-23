"""Compatibility import for Slack HTTP callback dispatching."""

from collections.abc import Callable
from typing import Any

from framework.slack.http_dispatcher import (
    HANDLER_SLACK_EVENT_CALLBACK,
    HANDLER_SLACK_INTERACTIVITY,
    SlackHttpDispatcher,
    configured_slack_event_tenants,
    get_slack_http_dispatcher,
    register_slack_turn_handler_factory,
)


def _build_app_slack_turn_handler(*, tenant_id: str, slack_client_factory: Callable[[str], Any]) -> Any:
    from app.slack_turn_handler import SlackAgentTurnHandler

    return SlackAgentTurnHandler(
        tenant_id=tenant_id,
        slack_client=None,
        slack_client_factory=slack_client_factory,
    )


def register_app_slack_turn_handler_factory() -> None:
    register_slack_turn_handler_factory(_build_app_slack_turn_handler)


__all__ = [
    "HANDLER_SLACK_EVENT_CALLBACK",
    "HANDLER_SLACK_INTERACTIVITY",
    "SlackHttpDispatcher",
    "configured_slack_event_tenants",
    "get_slack_http_dispatcher",
    "register_app_slack_turn_handler_factory",
    "register_slack_turn_handler_factory",
]
