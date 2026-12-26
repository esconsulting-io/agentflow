from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
from typing import Any, Protocol, cast

from agentflow_core.slack.actions import (
    normalize_registered_action,
    registered_slack_action_ids,
    registered_slack_view_action_ids,
)
from agentflow_core.slack.events import SlackTurn, normalize_slack_event
from agentflow_core.slack.interactive import REGENERATE_ACTION_ID, normalize_regenerate_action
from agentflow_core.slack.views import registered_slack_view_callback_ids

RegenerateActionCallable = Callable[[Mapping[str, Any]], Awaitable[None] | None]
# Answers a view button or modal submission inline; returns Slack's acknowledgement body, or None for a plain ack.
InlineInteractionCallable = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


class SlackTurnHandler(Protocol):
    async def handle_turn(self, turn: SlackTurn) -> None:
        """Handle a normalized Slack turn."""


AckCallable = Callable[..., Any]
TurnCallable = Callable[[SlackTurn], Awaitable[None] | None]


class SlackSocketWorker:
    """Acknowledge only after handlers have durably accepted the callback."""

    def __init__(
        self,
        turn_handler: SlackTurnHandler | TurnCallable,
        *,
        max_concurrency: int | None = None,
        regenerate_handler: RegenerateActionCallable | None = None,
    ) -> None:
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._turn_handler = turn_handler
        self._regenerate_handler = regenerate_handler
        self._semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None

    async def handle_envelope(self, envelope: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        turn = normalize_slack_event(envelope)
        if turn is not None:
            await self._process_turn(turn)
        await acknowledge_socket_mode_envelope(ack)

    async def handle_regenerate_action(self, payload: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        """Durably accept a Regenerate action before acknowledging its delivery."""
        if self._regenerate_handler is None:
            await acknowledge_socket_mode_envelope(ack)
            return
        action = normalize_regenerate_action(payload) or normalize_registered_action(payload)
        if action is None:
            await acknowledge_socket_mode_envelope(ack)
            return
        await self._run_regenerate_handler(payload)
        await acknowledge_socket_mode_envelope(ack)

    async def _process_turn(self, turn: SlackTurn) -> None:
        if self._semaphore is not None:
            async with self._semaphore:
                await self._run_turn_handler(turn)
            return
        await self._run_turn_handler(turn)

    async def _run_turn_handler(self, turn: SlackTurn) -> None:
        handler = getattr(self._turn_handler, "handle_turn", None)
        if not callable(handler):
            handler = cast(TurnCallable, self._turn_handler)
        result = handler(turn)
        if inspect.isawaitable(result):
            await result

    async def _run_regenerate_handler(self, action: Mapping[str, Any]) -> None:
        if self._semaphore is not None:
            async with self._semaphore:
                await self._invoke_regenerate_handler(action)
            return
        await self._invoke_regenerate_handler(action)

    async def _invoke_regenerate_handler(self, action: Mapping[str, Any]) -> None:
        if self._regenerate_handler is not None:
            result = self._regenerate_handler(action)
            if inspect.isawaitable(result):
                await result


async def run_bolt_socket_mode_worker(
    *,
    app_token: str,
    turn_handler: SlackTurnHandler | TurnCallable,
    bot_token: str | None = None,
    max_concurrency: int | None = None,
    regenerate_handler: RegenerateActionCallable | None = None,
    commands: list[str] | None = None,
    command_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    inline_handler: InlineInteractionCallable | None = None,
) -> None:
    """Run a Slack Bolt Socket Mode app and dispatch supported events.

    Production deployments should run this in a single dedicated worker
    process per Slack app token. Multi-install token lookup remains owned by
    the turn handler; this function only keeps the Socket Mode connection open
    and hands raw Slack event envelopes to ``SlackSocketWorker``.
    """
    normalized_app_token = app_token.strip() if isinstance(app_token, str) else ""
    if not normalized_app_token:
        raise ValueError("Slack Socket Mode app_token is required")
    normalized_bot_token = bot_token.strip() if isinstance(bot_token, str) else ""
    if not normalized_bot_token:
        raise ValueError("Slack Socket Mode bot_token is required")

    try:
        from slack_bolt.adapter.socket_mode.async_handler import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: ImportError becomes the worker's install error
            AsyncSocketModeHandler,
        )
        from slack_bolt.async_app import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: ImportError becomes the worker's install error
            AsyncApp,
        )
    except ImportError as exc:
        raise RuntimeError("slack-bolt must be installed to run the Slack Socket Mode worker") from exc

    app = AsyncApp(token=normalized_bot_token, process_before_response=True)
    worker = SlackSocketWorker(
        turn_handler,
        max_concurrency=max_concurrency,
        regenerate_handler=regenerate_handler,
    )

    async def _handle_event(body: Mapping[str, Any], ack: AckCallable) -> None:
        await worker.handle_envelope(body, ack)

    for event_type in (
        "message",
        "app_mention",
        "assistant_thread_started",
        "assistant_thread_context_changed",
    ):
        app.event(event_type)(_handle_event)

    if regenerate_handler is not None:

        async def _handle_regenerate(body: Mapping[str, Any], ack: AckCallable) -> None:
            await worker.handle_regenerate_action(body, ack)

        for action_id in (REGENERATE_ACTION_ID, *registered_slack_action_ids()):
            app.action(action_id)(_handle_regenerate)

    if inline_handler is not None:

        async def _handle_inline(body: dict[str, Any], ack: AckCallable) -> None:
            # Answer before acknowledging: a modal opens or submits only within Slack's 3-second window.
            await acknowledge_socket_mode_envelope(ack, await inline_handler(body))

        for action_id in registered_slack_view_action_ids():
            app.action(action_id)(_handle_inline)
        for callback_id in registered_slack_view_callback_ids():
            app.view(callback_id)(_handle_inline)

    if command_handler is not None:

        async def _handle_command(body: dict[str, Any], ack: AckCallable) -> None:
            await command_handler(body)
            await acknowledge_socket_mode_envelope(ack)

        for command in commands or []:
            app.command(command)(_handle_command)

    handler = AsyncSocketModeHandler(app, normalized_app_token)
    try:
        await handler.start_async()
    finally:
        await handler.close_async()


async def acknowledge_socket_mode_envelope(ack: AckCallable | None, response: Mapping[str, Any] | None = None) -> None:
    """Acknowledge a Socket Mode envelope, with Slack's response body when the interaction returns one."""
    if ack is None:
        return
    if response:
        result = ack(**response)
        if inspect.isawaitable(result):
            await result
        return
    try:
        result = ack()
    except TypeError:
        result = ack({})
    if inspect.isawaitable(result):
        await result
