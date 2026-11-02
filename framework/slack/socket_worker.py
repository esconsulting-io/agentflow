from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
from typing import Any, Protocol, cast

from framework.slack.events import SlackTurn, normalize_slack_event
from framework.slack.interactive import REGENERATE_ACTION_ID, normalize_regenerate_action

RegenerateActionCallable = Callable[[Mapping[str, Any]], Awaitable[None] | None]


class SlackTurnHandler(Protocol):
    async def handle_turn(self, turn: SlackTurn) -> None:
        """Handle a normalized Slack turn."""


class SlackTurnDeduper(Protocol):
    async def should_process(self, turn: SlackTurn) -> bool:
        """Return false when this Slack event has already been received."""
        ...


AckCallable = Callable[..., Any]
TurnCallable = Callable[[SlackTurn], Awaitable[None] | None]
DeduperCallable = Callable[[SlackTurn], Awaitable[bool] | bool]


class SlackSocketWorker:
    """Acknowledge only after handlers have durably accepted the callback."""

    def __init__(
        self,
        turn_handler: SlackTurnHandler | TurnCallable,
        *,
        deduper: SlackTurnDeduper | DeduperCallable | None = None,
        max_concurrency: int | None = None,
        regenerate_handler: RegenerateActionCallable | None = None,
    ) -> None:
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._turn_handler = turn_handler
        self._deduper = deduper
        self._regenerate_handler = regenerate_handler
        self._semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None

    async def handle_envelope(self, envelope: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        turn = normalize_slack_event(envelope)
        if turn is not None and await self._should_process(turn):
            await self._process_turn(turn)
        await acknowledge_socket_mode_envelope(ack)

    async def handle_regenerate_action(self, payload: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        """Durably accept a Regenerate action before acknowledging its delivery."""
        if self._regenerate_handler is None:
            await acknowledge_socket_mode_envelope(ack)
            return
        action = normalize_regenerate_action(payload)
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

    async def _should_process(self, turn: SlackTurn) -> bool:
        if self._deduper is None:
            return True
        dedupe_func = getattr(self._deduper, "should_process", None)
        if not callable(dedupe_func):
            dedupe_func = cast(DeduperCallable, self._deduper)
        result = dedupe_func(turn)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)


async def run_bolt_socket_mode_worker(
    *,
    app_token: str,
    turn_handler: SlackTurnHandler | TurnCallable,
    bot_token: str | None = None,
    deduper: SlackTurnDeduper | DeduperCallable | None = None,
    max_concurrency: int | None = None,
    regenerate_handler: RegenerateActionCallable | None = None,
    commands: list[str] | None = None,
    command_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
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
        from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
        from slack_bolt.async_app import AsyncApp
    except ImportError as exc:
        raise RuntimeError("slack-bolt must be installed to run the Slack Socket Mode worker") from exc

    app = AsyncApp(token=normalized_bot_token, process_before_response=True)
    worker = SlackSocketWorker(
        turn_handler,
        deduper=deduper,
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

        app.action(REGENERATE_ACTION_ID)(_handle_regenerate)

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


async def acknowledge_socket_mode_envelope(ack: AckCallable | None) -> None:
    """Acknowledge a Socket Mode envelope before doing any normalization or runtime work."""
    if ack is None:
        return
    try:
        result = ack()
    except TypeError:
        result = ack({})
    if inspect.isawaitable(result):
        await result
