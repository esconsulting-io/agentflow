"""Slack HTTP callback app-layer turn handler registration."""

from collections.abc import Callable
from typing import Any

from app.channel_runtime import AgentFlowChannelRuntimeService
from framework.slack.http_dispatcher import register_slack_turn_handler_factory
from framework.slack.turn_handler import SlackAgentTurnHandler


def _build_app_slack_turn_handler(
    *, tenant_id: str, slack_client_factory: Callable[[str], Any], integration_service: Any
) -> Any:
    return SlackAgentTurnHandler(
        tenant_id=tenant_id,
        slack_client=None,
        runtime_factory=AgentFlowChannelRuntimeService,
        slack_client_factory=slack_client_factory,
        integration_service=integration_service,
    )


def register_app_slack_turn_handler_factory() -> None:
    register_slack_turn_handler_factory(_build_app_slack_turn_handler)
