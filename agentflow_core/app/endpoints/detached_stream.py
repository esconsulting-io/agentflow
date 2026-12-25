"""Detached chat streaming: idle/ceiling watchdog, SSE relay, and the
detached-run consumption and preflight stream lifecycle."""

import asyncio
from collections.abc import Callable, Coroutine
import contextlib
from typing import Any

from redis.exceptions import RedisError
from starlette.responses import JSONResponse, StreamingResponse

from agentflow_core.agent_chat_error_classifier import classification_from_error_info, enrich_error_info
from agentflow_core.app.conversations.budget_warning_service import (
    BudgetWarningPayload,
    BudgetWarningPreflight,
    project_completed_turn,
)
from agentflow_core.app.endpoints.chat_replay import _existing_chat_stream_event, existing_chat_response_payload
from agentflow_core.app.endpoints.shared import _persist_error_assistant_message, logger
from agentflow_core.app.endpoints.sse_event_shapes import (
    stream_detached_event,
    utc_event_timestamp,
)
from agentflow_core.cancellation import cancel_call, is_call_active
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.config.settings import settings
from agentflow_core.conversations.foreground_approval_wait import is_foreground_approval_event
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.execution import detached_run_state
from agentflow_core.execution.request_lock import RequestLockLease
from agentflow_core.security.redaction import exception_log_data, redact_text, redact_value
from agentflow_core.streaming.agent_events import AgentDelivery, AgentEventStream
from agentflow_core.streaming.capacity import SseSlotLease
from agentflow_core.streaming.event_json import error_frame
from agentflow_core.streaming.response import create_sse_response
from agentflow_core.streaming.run_contract import CallbackChatAccepted
from agentflow_core.streaming.run_event_journal import RunEventJournal
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.redis_pool import get_shared_redis

PREFLIGHT_FAILURE_FINALIZATION_TIMEOUT_SECONDS = 5.0


class _DetachedRunIdleWatchdog:
    """Governs a detached run via inactivity and a wall-clock hard ceiling.

    A chat run is consumed in a background task so its answer persists for
    reconnect even after the originating browser SSE closes (the relay is
    created with ``cancel_on_disconnect=False``). A detached run (no SSE
    subscriber: neither the originating relay nor a recovery-stream
    reconnect) must keep running for as long as it is doing useful work —
    long autonomous jobs must not be killed merely for being long while the
    user is away — but an *abandoned* run that is no longer making progress,
    or one stuck in a runaway loop, must not bill tokens forever.

    Cross-worker shared state:
    * Both governance inputs — subscriber presence and last-progress time —
      live in Redis keyed by ``root_call_id`` (see
      ``framework.execution.detached_run_state``), so a run consumed on worker A
      is governed correctly when a recovery-stream reconnect on worker B is
      watching it, and progress observed only on the consuming worker is
      visible to the poll wherever it runs. Without Redis the state degrades
      to per-process (single-worker correct, best-effort otherwise), matching
      the request-dedup and SSE-slot patterns.

    Progress signal:
    * "Progress" is the run being actively worked. The consume loop stamps
      progress (a) per emitted event and (b) on a coarse heartbeat while any
      tool call is in flight (between its ``START`` and ``END``), so a single
      long-running tool that emits no events for longer than the idle window
      is not mistaken for an abandoned run. The watchdog only *reads* the
      stamp on a coarse poll.

    Inactivity:
    * The poll reads the cross-worker subscriber count each tick. While any
      subscriber is attached (this worker's relay or a recovery stream on any
      worker) the run is being watched and is never idle-cancelled. Once the
      count reaches zero the run is detached, and the poll cancels the
      still-active run after it has made no progress for
      ``DETACHED_RUN_IDLE_CANCEL_SECONDS`` continuous seconds. A detached run
      that keeps making progress survives indefinitely under this check.
    * Registration stamps the initial progress mark, covering the "never
      attached, never emitted" case.

    Hard ceiling (independent backstop, always armed):
    * ``DETACHED_RUN_HARD_CEILING_SECONDS`` is a conservative wall-clock
      safety net against an abandoned-but-still-emitting runaway (e.g. an
      infinite tool loop), NOT a normal-operation limit — its default is
      generous. Independent of subscriber state and of the inactivity timer:
      even an actively-emitting detached run is cancelled once wall-clock
      since run start exceeds the ceiling.

    Both checks cancel only a still-active run (``is_call_active``) via the
    same ``cancel_call`` path the explicit cancel endpoint uses — the run's
    existing detached consumer turns the flipped token into the normal
    terminal/cancellation event and durable finalization.

    The watchdog is owned by ``consume_detached_chat_stream``: registered
    when consumption starts and force-removed in its ``finally``, so a run
    that finishes (normally or cancelled) never leaves a dangling task —
    neither the inactivity poll nor the ceiling task — and its Redis state is
    cleared.
    """

    _POLL_DIVISOR = 4
    _MIN_POLL_SECONDS = 0.01
    _MAX_POLL_SECONDS = 15.0

    def __init__(self, root_call_id: str, idle_seconds: float, hard_ceiling_seconds: float) -> None:
        self._root_call_id = root_call_id
        self._idle_seconds = idle_seconds
        self._hard_ceiling_seconds = hard_ceiling_seconds
        self._idle_task: asyncio.Task[None] | None = None
        self._ceiling_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._finished = False

    async def arm(self) -> None:
        """Stamp the initial progress mark and start the poll and hard ceiling.

        Called once at registration (no subscriber yet); the registration
        time is the initial progress mark, covering the "never attached,
        never emitted" case. The poll stays armed for the run's lifetime and
        reads the cross-worker subscriber count each tick, so an attach on
        any worker keeps the run alive without disarming a local task.
        """
        async with self._lock:
            if self._finished:
                return
            await detached_run_state.note_progress(self._root_call_id)
            if self._idle_task is None:
                self._idle_task = asyncio.create_task(self._inactivity_poll())
            if self._ceiling_task is None:
                self._ceiling_task = asyncio.create_task(self._hard_ceiling())

    async def finish(self) -> None:
        """Stop governing: the run reached a terminal state on its own."""
        async with self._lock:
            self._finished = True
            idle = self._idle_task
            self._idle_task = None
            ceiling = self._ceiling_task
            self._ceiling_task = None
            await self._cancel_task(idle)
            await self._cancel_task(ceiling)

    @staticmethod
    async def _cancel_task(task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def _poll_interval(self) -> float:
        return min(
            self._MAX_POLL_SECONDS,
            max(self._MIN_POLL_SECONDS, self._idle_seconds / self._POLL_DIVISOR),
        )

    async def _cancel_active(self, reason: str) -> bool:
        """Cancel the run if its runtime call is active. Returns active-ness.

        ``False`` means there was no active call to cancel — the run is
        either not yet active (still in the detached prep phase before
        ``agent.run``) or already terminal. The inactivity poll uses this to
        avoid burning out on a pre-active run.
        """
        if not await is_call_active(self._root_call_id):
            return False
        # ``cancel_call`` with no owner is the admin/internal wildcard — the
        # same owner-bypass the SSE-disconnect path uses to cancel its own
        # stream without re-resolving the run owner. The run's existing
        # detached consumer turns the flipped token into the normal
        # terminal/cancellation event and durable finalization.
        cancelled = await cancel_call(self._root_call_id)
        if cancelled:
            logger.info(f"Cancelled detached run {self._root_call_id}: {reason}")
        else:
            logger.info(
                f"Detached-run governance for {self._root_call_id} found no active call to cancel "
                f"({reason}); run likely already completed"
            )
        return True

    async def _inactivity_poll(self) -> None:
        try:
            interval = self._poll_interval()
            while True:
                await asyncio.sleep(interval)
                if await detached_run_state.subscriber_count(self._root_call_id) > 0:
                    # A subscriber on this or another worker is watching the
                    # run: it is not abandoned, so the inactivity check does
                    # not apply this tick. The hard ceiling still governs it.
                    continue
                idle_for = await detached_run_state.seconds_since_progress(self._root_call_id)
                if idle_for is not None and idle_for >= self._idle_seconds:
                    if await self._cancel_active(
                        f"no progress for {idle_for:.0f}s while detached (idle window {self._idle_seconds:.0f}s)"
                    ):
                        return
                    # No active call yet: the run is still in its detached prep
                    # phase before ``agent.run`` arms the runtime call (a prep
                    # gather + DB stalls can exceed the idle window). Refresh
                    # the progress mark and keep polling so the run gets a full
                    # idle window once it actually starts, instead of leaving
                    # it governed only by the hard ceiling.
                    await detached_run_state.note_progress(self._root_call_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — last line of a detached task: log loudly, never leak
            logger.exception(
                f"Inactivity poll for detached run {self._root_call_id} failed",
                event="detached_stream.inactivity_poll.failed",
            )

    async def _hard_ceiling(self) -> None:
        try:
            await asyncio.sleep(self._hard_ceiling_seconds)
            await self._cancel_active(
                f"exceeded detached-run hard ceiling of {self._hard_ceiling_seconds:.0f}s wall-clock"
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — last line of a detached task: log loudly, never leak
            logger.exception(
                f"Hard-ceiling watchdog for detached run {self._root_call_id} failed",
                event="detached_stream.hard_ceiling.failed",
            )


# Active idle watchdogs keyed by ``root_call_id``. These hold the per-worker
# asyncio poll/ceiling tasks for runs consumed on THIS worker; the governance
# state they read (subscriber presence, last-progress time) is shared across
# workers via ``framework.execution.detached_run_state``. A run consumed on
# another worker has no entry here, but its subscriber/progress state is still
# visible to that worker's poll.
class _IdleWatchdogs:
    """This worker's idle watchdogs, by root call id; writes hold ``_DETACHED_RUN_IDLE_WATCHDOGS_LOCK``."""

    __slots__ = ("by_root",)

    def __init__(self) -> None:
        self.by_root: dict[str, _DetachedRunIdleWatchdog] = {}


_idle_watchdogs = _IdleWatchdogs()


_DETACHED_RUN_IDLE_WATCHDOGS_LOCK = asyncio.Lock()


async def register_detached_run_watchdog(root_call_id: str) -> _DetachedRunIdleWatchdog:
    """Create the idle watchdog for a detached run before consumption starts."""
    watchdog = _DetachedRunIdleWatchdog(
        root_call_id,
        settings.DETACHED_RUN_IDLE_CANCEL_SECONDS,
        settings.DETACHED_RUN_HARD_CEILING_SECONDS,
    )
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        _idle_watchdogs.by_root[root_call_id] = watchdog
    await watchdog.arm()
    return watchdog


async def finish_detached_run_watchdog(root_call_id: str) -> None:
    """Remove and disarm the idle watchdog when a detached run terminates."""
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        watchdog = _idle_watchdogs.by_root.pop(root_call_id, None)
    if watchdog is not None:
        await watchdog.finish()
    await detached_run_state.clear_run_state(root_call_id)


async def detached_run_subscriber_attached(root_call_id: str) -> str:
    """Record a subscriber for a detached run; return its detach token.

    Works regardless of which worker consumes the run: presence is recorded
    in the shared store, so a recovery stream on a worker without the
    consuming watchdog still keeps the run alive. The returned token must be
    passed to :func:`detached_run_subscriber_detached`; only that exact token
    is removed, so a detach that never attached cannot corrupt the count.
    """
    return await detached_run_state.attach_subscriber(root_call_id)


async def detached_run_subscriber_detached(root_call_id: str, token: str) -> None:
    """Remove a subscriber recorded by :func:`detached_run_subscriber_attached`."""
    await detached_run_state.detach_subscriber(root_call_id, token)


async def detached_run_subscriber_refresh(root_call_id: str, token: str) -> None:
    """Re-anchor a still-connected subscriber so a long watch is not TTL-evicted."""
    await detached_run_state.refresh_subscriber(root_call_id, token)


async def detached_run_note_progress(root_call_id: str) -> None:
    """Stamp run progress in the shared store (per event and tool heartbeat)."""
    await detached_run_state.note_progress(root_call_id)


class _DetachedSseRelay:
    """Best-effort single-subscriber relay for events from a background run.

    The background run must never wait on browser delivery. If the subscriber
    disconnects or falls behind the bounded queue, the relay detaches and the
    run continues without live event delivery.
    """

    _DONE = object()

    def __init__(
        self,
        *,
        max_queue_size: int = 512,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        journal: RunEventJournal | None = None,
        include_trace_phases: bool = False,
    ) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)
        self._include_trace_phases = include_trace_phases
        self._journal = journal
        self._subscriber_attached = True
        self._closed = False
        self._approval_parked = False
        self._root_call_id = root_call_id
        self._conversation_id = conversation_id

    async def publish(self, event: Any) -> None:
        """Publish an event while the SSE subscriber is still attached."""

        if is_foreground_approval_event(event):
            self._approval_parked = True
        if self._journal is not None:
            try:
                event = await self._journal.publish(event, include_trace_phases=self._include_trace_phases)
                if event is None:
                    return
            except Exception:  # noqa: BLE001 - a failed public projection or recording must not stop the run.
                # A failed recording cannot justify replaying or cancelling a paid provider call.
                logger.warning(
                    "Run event replay interrupted",
                    event="run_event_replay_interrupted",
                    data={"root_call_id": self._root_call_id},
                    exc_info=True,
                )
                self._journal = None
                self._close(terminal_event=self._stream_detached_event("replay_unavailable"), discard_queued=True)
                return
        if not self._subscriber_attached or self._closed:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._close(
                terminal_event=self._stream_detached_event("subscriber_overrun"),
                discard_queued=True,
            )

    async def finish(self) -> None:
        """Signal stream completion if the subscriber is still attached."""
        lease = current_root_turn()
        if lease is not None and lease.preserved_for_recovery:
            # The certified interrupted owner has relinquished writes. Its
            # successor, rather than a terminal journal seal, owns the stream.
            self._journal = None
        if self._journal is not None:
            try:
                if self._approval_parked:
                    await self._journal.suspend()
                else:
                    await self._journal.finish()
            except (RedisError, TimeoutError):
                logger.warning(
                    "Could not seal run event replay",
                    event="run_event_replay_interrupted",
                    data={"root_call_id": self._root_call_id},
                )
            self._journal = None
        self._close()

    async def stream(self):
        """Yield events to SSE without owning the background execution.

        Entering this generator is the originating request's SSE subscriber
        attaching; its ``finally`` is that subscriber detaching. Reporting
        presence here (not at construction) keeps the attach/detach signal in
        an async context and race-free with watchdog registration, which the
        spawn site performs before this generator is consumed.
        """
        subscriber_token: str | None = None
        try:
            if self._root_call_id is not None:
                try:
                    subscriber_token = await detached_run_subscriber_attached(self._root_call_id)
                except Exception as exc:  # noqa: BLE001 - relay delivery can continue without watchdog presence.
                    logger.warning(
                        "Detached SSE relay subscriber attach failed",
                        event="detached_stream.relay.subscriber_attach_failed",
                        data={"root_call_id": self._root_call_id, **exception_log_data(exc)},
                        exc_info=True,
                    )
            while True:
                if self._closed and self._queue.empty():
                    return
                item = await self._queue.get()
                if item is self._DONE:
                    return
                yield item
        finally:
            # Detach only the token this generator actually attached: an attach
            # that raised leaves ``subscriber_token`` None, so a failed attach
            # never decrements another subscriber's presence.
            if self._root_call_id is not None and subscriber_token is not None:
                try:
                    await detached_run_subscriber_detached(self._root_call_id, subscriber_token)
                except Exception as exc:  # noqa: BLE001 - close must still run after watchdog cleanup failure.
                    logger.warning(
                        "Detached SSE relay subscriber detach failed",
                        event="detached_stream.relay.subscriber_detach_failed",
                        data={"root_call_id": self._root_call_id, **exception_log_data(exc)},
                        exc_info=True,
                    )
            self._close()

    def _stream_detached_event(self, reason: str) -> dict[str, Any]:
        return stream_detached_event(
            root_call_id=self._root_call_id,
            conversation_id=self._conversation_id,
            reason=reason,
        )

    def _close(self, terminal_event: Any | None = None, *, discard_queued: bool = False) -> None:
        self._subscriber_attached = False
        if self._closed:
            return
        self._closed = True
        if discard_queued:
            while not self._queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._queue.get_nowait()
        if terminal_event is not None:
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(terminal_event)
        if self._queue.empty():
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(self._DONE)


def _detached_stream_error_payload(root_call_id: str, error_info: dict[str, Any]) -> dict[str, Any]:
    safe_error_info = redact_value(error_info)
    classification = classification_from_error_info(safe_error_info) if isinstance(safe_error_info, dict) else {}
    return error_frame(
        call_id=root_call_id,
        root_call_id=root_call_id,
        content={
            "error_type": safe_error_info.get("error_type", "ExecutionError")
            if isinstance(safe_error_info, dict)
            else "ExecutionError",
            "error_message": safe_error_info.get("error_message", "Execution failed")
            if isinstance(safe_error_info, dict)
            else "Execution failed",
            **classification,
        },
        timestamp=utc_event_timestamp(),
    )


async def consume_detached_chat_stream(
    *,
    event_generator: Any,
    relay: _DetachedSseRelay,
    conversation_id: str,
    user_id: str | None,
    tenant_name: str,
    agent_id: str | None,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
    conversation_run_id: str | None,
    schedule_memory: bool = True,
    budget_warning_preflight: BudgetWarningPreflight | None = None,
    execution_resources: contextlib.AsyncExitStack | None = None,
) -> None:
    """Consume an agent run independently from the browser's SSE connection.

    The caller flips ``consume_started`` before invoking this consumer and then
    bare-``raise``s on failure, trusting the consumer to own all run/lock/relay/
    watchdog cleanup once consumption is entered.
    """

    async def _project_budget_warning() -> BudgetWarningPayload | None:
        if user_id is None:
            return None
        return await project_completed_turn(
            tenant_id=tenant_name,
            user_id=user_id,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            preflight=budget_warning_preflight,
        )

    try:
        await agent_chat_runtime.consume_agent_chat_stream(
            event_generator=event_generator,
            sink=relay,
            conversation_id=conversation_id,
            user_id=user_id,
            tenant_name=tenant_name,
            agent_id=agent_id,
            root_call_id=root_call_id,
            lock_lease=lock_lease,
            conversation_run_id=conversation_run_id,
            schedule_memory=schedule_memory,
            note_progress_func=detached_run_note_progress,
            finish_watchdog=lambda: finish_detached_run_watchdog(root_call_id),
            error_event_factory=_detached_stream_error_payload,
            budget_warning_func=_project_budget_warning,
        )
    finally:
        if execution_resources is not None:
            await execution_resources.aclose()


def agent_turn_http_response(result: AgentEventStream | CallbackChatAccepted) -> StreamingResponse | JSONResponse:
    """Deliver public events or an accepted callback receipt through HTTP."""
    if isinstance(result, CallbackChatAccepted):
        return JSONResponse(status_code=202, content=result.model_dump(mode="json"))
    source, lease = result.take_source()
    return create_sse_response(
        source,
        journaled=result.journaled,
        cancel_on_disconnect=False,
        include_trace_phases=result.include_trace_phases,
        sse_lease=lease,
    )


async def start_detached_agent_events(
    *,
    conversation_id: str,
    root_call_id: str,
    tenant_name: str | None = None,
    run_detached: Callable[[_DetachedSseRelay], Coroutine[Any, Any, None]],
    description: str,
    accepted_event: JsonObject | None = None,
    event_generator: Any | None = None,
    include_trace_phases: bool = False,
    sse_lease: SseSlotLease | None = None,
    delivery: AgentDelivery | None = None,
) -> Any:
    """Publish the accepted event and fire ``run_detached`` on a fresh relay.

    Without ``delivery`` return owned public events. A synchronous delivery
    adapter takes the source before the producer starts, so construction failure
    still closes preparation and releases capacity without dispatching execution.

    Immediate-consume callers (direct tool / sub-agent / non-stream-stream
    chat tail) pass a ``run_detached`` that invokes
    ``consume_detached_chat_stream`` over an already-built ``event_generator``;
    passing that generator here lets the setup-failure path ``aclose`` it.
    Preflight callers (chat stream) build their generator *inside*
    ``run_detached`` and pass no ``event_generator`` — there is nothing to
    close from this frame on failure.
    """
    # Register the idle watchdog before creating the relay so the relay's attach
    # path can find it and the never-attached fast path cannot arm early.
    await register_detached_run_watchdog(root_call_id)
    try:
        redis = await get_shared_redis() if tenant_name else None
        journal = (
            RunEventJournal(redis, tenant_name, conversation_id, root_call_id)
            if redis is not None and tenant_name
            else None
        )
        if journal is not None:
            try:
                await journal.start()
            except (RedisError, TimeoutError):
                logger.warning(
                    "Could not start run event replay",
                    event="run_event_replay_unavailable",
                    data={"root_call_id": root_call_id},
                )
                journal = None
        relay = _DetachedSseRelay(
            root_call_id=root_call_id,
            conversation_id=conversation_id,
            journal=journal,
            include_trace_phases=include_trace_phases,
        )
        if accepted_event is not None:
            await relay.publish(accepted_event)
        events = AgentEventStream(
            relay.stream(),
            journaled=journal is not None,
            include_trace_phases=include_trace_phases,
            lease=sse_lease,
        )
        response = delivery(events) if delivery is not None else events
        fire_and_forget(run_detached(relay), description=description)
        return response
    except BaseException:
        if sse_lease is not None:
            sse_lease.release()
        await finish_detached_run_watchdog(root_call_id)
        if event_generator is not None and hasattr(event_generator, "aclose"):
            with contextlib.suppress(Exception):
                await event_generator.aclose()
        raise


async def _finish_preflight_detached_stream(
    *,
    relay: _DetachedSseRelay,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
) -> None:
    try:
        if lock_lease is not None:
            try:
                await lock_lease.release()
            except Exception as exc:  # noqa: BLE001 - terminal stream cleanup still needs to finish.
                logger.warning(
                    "Failed to release preflight detached request lock",
                    event="detached_stream.preflight.lock_release_failed",
                    data={
                        "tenant": lock_lease.tenant_id,
                        "conversation_id": lock_lease.conversation_id,
                        "message_id": lock_lease.message_id,
                        **exception_log_data(exc),
                    },
                    exc_info=True,
                )
    finally:
        await relay.finish()
        await finish_detached_run_watchdog(root_call_id)


async def _fail_preflight_detached_stream(
    *,
    relay: _DetachedSseRelay,
    conversation_id: str,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
    conversation_run_id: str | None,
    user_message_persisted: bool,
    exc: BaseException,
) -> None:
    error_info = enrich_error_info(
        {
            "error_type": redact_text(type(exc).__name__, max_chars=256),
            "error_message": redact_text(str(exc)),
            "root_call_id": root_call_id,
        },
        exc=exc if isinstance(exc, Exception) else None,
        request_id=root_call_id,
    )

    async def _persist_error() -> None:
        try:
            await _persist_error_assistant_message(
                conversation_id,
                error_info.get("error_type", "ExecutionError"),
                error_info.get("error_message", "Execution failed."),
                error_info,
                root_call_id=root_call_id,
            )
        except Exception as persist_exc:  # noqa: BLE001 - preserve the stream failure path.
            logger.warning(
                "Failed to persist preflight stream error",
                event="detached_stream.preflight.error_persist_failed",
                data={"conversation_id": conversation_id, **exception_log_data(persist_exc)},
                exc_info=True,
            )

    try:
        await relay.publish(_detached_stream_error_payload(root_call_id, error_info))
        # Persistence precedes sealing. Settlement has its own deadline because
        # a timeout cancellation delivered during persistence cannot bound a finally await.
        # These two phases can take at most two finalization budgets (10 seconds by default).
        try:
            async with asyncio.timeout(PREFLIGHT_FAILURE_FINALIZATION_TIMEOUT_SECONDS):
                lease = current_root_turn()
                if (
                    user_message_persisted
                    and lease is not None
                    and lease.run_id is not None
                    and lease.run_id == conversation_run_id
                ):
                    await _persist_error()
        except TimeoutError:
            logger.warning(
                f"Timed out persisting preflight stream error for conversation_id={conversation_id}",
                event="detached_stream.preflight.error_persist_timeout",
            )
        finally:
            try:
                async with asyncio.timeout(PREFLIGHT_FAILURE_FINALIZATION_TIMEOUT_SECONDS):
                    await agent_chat_runtime.settle_conversation_run(
                        run_id=conversation_run_id,
                        status="failed",
                        error_info=error_info,
                    )
            except TimeoutError:
                logger.warning(
                    f"Timed out settling preflight stream failure for conversation_id={conversation_id}; "
                    "orphan recovery will settle an open run",
                    event="detached_stream.preflight.failure_settle_timeout",
                )
    finally:
        await _finish_preflight_detached_stream(
            relay=relay,
            root_call_id=root_call_id,
            lock_lease=lock_lease,
        )


async def _cancel_preflight_detached_stream(
    *,
    relay: _DetachedSseRelay,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
    conversation_run_id: str | None,
) -> None:
    try:
        async with asyncio.timeout(PREFLIGHT_FAILURE_FINALIZATION_TIMEOUT_SECONDS):
            await agent_chat_runtime.settle_conversation_run(
                run_id=conversation_run_id,
                status="cancelled",
                error_info=None,
            )
    except TimeoutError:
        logger.warning(
            f"Timed out finalizing cancelled stream preflight root_call_id={root_call_id}",
            event="detached_stream.preflight.cancel_finalize_timeout",
        )
    finally:
        await _finish_preflight_detached_stream(
            relay=relay,
            root_call_id=root_call_id,
            lock_lease=lock_lease,
        )


async def _recover_duplicate_detached_stream(
    *,
    relay: _DetachedSseRelay,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str | None,
    lock_lease: RequestLockLease | None,
) -> bool:
    existing_response = await existing_chat_response_payload(conversation_id, message_id, user_id=user_id)
    if existing_response is None:
        return False
    try:
        await relay.publish(_existing_chat_stream_event(existing_response))
    finally:
        await _finish_preflight_detached_stream(
            relay=relay,
            root_call_id=root_call_id,
            lock_lease=lock_lease,
        )
    return True
