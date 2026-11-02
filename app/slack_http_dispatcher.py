"""Slack HTTP callback app-layer turn handler registration."""

from collections.abc import Callable
from typing import Any

from framework.slack.http_dispatcher import register_slack_turn_handler_factory


def _build_app_slack_turn_handler(
    *, tenant_id: str, slack_client_factory: Callable[[str], Any], integration_service: Any
) -> Any:
    from app.slack_turn_handler import SlackAgentTurnHandler

    return SlackAgentTurnHandler(
        tenant_id=tenant_id,
        slack_client=None,
        slack_client_factory=slack_client_factory,
        integration_service=integration_service,
    )


def register_app_slack_turn_handler_factory() -> None:
    from framework.slack import file_delivery  # noqa: F401 - register durable delivery handlers on every worker

    register_slack_turn_handler_factory(_build_app_slack_turn_handler)
