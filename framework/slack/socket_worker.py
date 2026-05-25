from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
from typing import Any, Protocol, cast

from framework.logging.enhanced_logger import get_logger
from framework.slack.events import SlackTurn, normalize_slack_event

logger = get_logger()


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
    """Socket Mode worker skeleton that acks immediately and processes turns asynchronously."""

    def __init__(
        self,
        turn_handler: SlackTurnHandler | TurnCallable,
        *,
        deduper: SlackTurnDeduper | DeduperCallable | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._turn_handler = turn_handler
        self._deduper = deduper
        self._semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None
        self._tasks: set[asyncio.Task[None]] = set()

    async def handle_envelope(self, envelope: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        await acknowledge_socket_mode_envelope(ack)
        turn = normalize_slack_event(envelope)
        if turn is None:
            return
        if not await self._should_process(turn):
            return

        task = asyncio.create_task(self._process_turn(turn))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for currently scheduled processing tasks. Useful for shutdown and tests."""
        if not self._tasks:
            return
        await asyncio.gather(*self._tasks)

    async def _process_turn(self, turn: SlackTurn) -> None:
        if self._semaphore is not None:
            async with self._semaphore:
                await self._run_turn_handler(turn)
            return
        await self._run_turn_handler(turn)

    async def _run_turn_handler(self, turn: SlackTurn) -> None:
        try:
            handler = getattr(self._turn_handler, "handle_turn", None)
            if not callable(handler):
                handler = cast(TurnCallable, self._turn_handler)
            result = handler(turn)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(
                "Slack Socket Mode turn processing failed",
                event="slack_socket_turn_failed",
                data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": turn.message_id},
            )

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

    try:
        from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
        from slack_bolt.async_app import AsyncApp
    except ImportError as exc:
        raise RuntimeError("slack-bolt must be installed to run the Slack Socket Mode worker") from exc

    app = AsyncApp(token=bot_token)
    worker = SlackSocketWorker(turn_handler, deduper=deduper, max_concurrency=max_concurrency)

    async def _handle_event(body: Mapping[str, Any], ack: AckCallable) -> None:
        await worker.handle_envelope(body, ack)

    for event_type in (
        "message",
        "app_mention",
        "assistant_thread_started",
        "assistant_thread_context_changed",
        "file_shared",
    ):
        app.event(event_type)(_handle_event)

    handler = AsyncSocketModeHandler(app, normalized_app_token)
    await handler.start_async()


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
