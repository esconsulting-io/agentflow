from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
import inspect
from typing import Any, Protocol, cast

from framework.logging.enhanced_logger import get_logger
from framework.slack.events import SlackTurn, normalize_slack_event
from framework.slack.interactive import REGENERATE_ACTION_ID, SlackRegenerateAction, normalize_regenerate_action

logger = get_logger()

RegenerateActionCallable = Callable[[SlackRegenerateAction], Awaitable[None] | None]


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
        regenerate_handler: RegenerateActionCallable | None = None,
    ) -> None:
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._turn_handler = turn_handler
        self._deduper = deduper
        self._regenerate_handler = regenerate_handler
        self._semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None
        self._tasks: set[asyncio.Task[None]] = set()

    async def handle_envelope(self, envelope: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        await acknowledge_socket_mode_envelope(ack)
        turn = normalize_slack_event(envelope)
        if turn is None:
            return
        if not await self._should_process(turn):
            return

        self._spawn(self._process_turn(turn))

    async def handle_regenerate_action(self, payload: Mapping[str, Any], ack: AckCallable | None = None) -> None:
        """Ack a Regenerate ``block_actions`` payload within 3s, then re-run asynchronously."""
        await acknowledge_socket_mode_envelope(ack)
        if self._regenerate_handler is None:
            return
        action = normalize_regenerate_action(payload)
        if action is None:
            return
        self._spawn(self._run_regenerate_handler(action))

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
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

    async def _run_regenerate_handler(self, action: SlackRegenerateAction) -> None:
        if self._semaphore is not None:
            async with self._semaphore:
                await self._invoke_regenerate_handler(action)
            return
        await self._invoke_regenerate_handler(action)

    async def _invoke_regenerate_handler(self, action: SlackRegenerateAction) -> None:
        handler = self._regenerate_handler
        if handler is None:
            return
        try:
            result = handler(action)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(
                "Slack Socket Mode regenerate action failed",
                event="slack_socket_regenerate_failed",
                data={
                    "channel_id": action.notice_channel_id,
                    "thread_ts": action.target.thread_ts,
                    "user_part_id": action.target.user_part_id,
                },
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
    regenerate_handler: RegenerateActionCallable | None = None,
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

    app = AsyncApp(token=normalized_bot_token)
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
