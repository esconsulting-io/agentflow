"""Supervised background loops: the one place a worker may loop forever (rulebook ASYNC-3, roadmap C27).

Two building blocks:

- ``supervise(name, factory)`` starts a named, owned task that runs ``factory()``. If the loop ever returns or
  raises, it is logged and restarted with capped exponential backoff, so a crashed worker cannot silently vanish.
  ``supervised_tasks()`` lists each loop with its restart count, last failure and last heartbeat for health
  reporting. ``stop_supervised(tasks, timeout_seconds=...)`` cancels every loop at once at shutdown and waits for them
  together under one deadline.
- ``run_per_tenant_poller(spec, tenant_names)`` is the per-tenant polling loop every tenant worker shares. Each pass
  visits the current tenants in bounded chunks, each tenant under ``tenant_context`` and its own timeout. A tenant
  that keeps failing or timing out is skipped for a growing backoff window, so one slow tenant cannot stall the
  others. ``run_periodic`` is the same loop for work that is not per tenant. Both record a heartbeat on the enclosing
  supervised loop after every pass, so a loop that is alive but stuck shows a growing heartbeat age.

Code in ``app/lifespan.py`` and ``framework/workers/`` never writes ``while True:`` itself; the ratchet rule
``ASYNC-3/while-true`` holds that at zero outside this module.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
import time
from typing import Final, NoReturn

from agentflow_core.database.connection import tenant_context
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import MetricsClient

logger = get_logger()

_SUPERVISED_MARKER: Final = "_agentflow_supervised_name"
# A loop is stale once it has gone this long past twice its own interval without finishing a pass.
HEARTBEAT_STALE_GRACE_SECONDS: Final = 900.0


@dataclass(slots=True)
class SupervisedLoop:
    """Health record for one supervised loop."""

    name: str
    restarts: int = 0
    last_error_type: str | None = None
    last_restart_monotonic: float | None = None
    started_monotonic: float = field(default_factory=time.monotonic)
    last_heartbeat_monotonic: float | None = None
    interval_seconds: float = 0.0
    stale_reported: bool = False

    def heartbeat_age_seconds(self, now: float | None = None) -> float:
        """Seconds since the loop last finished a pass; before its first pass, seconds since it started."""
        reference = (
            self.last_heartbeat_monotonic if self.last_heartbeat_monotonic is not None else self.started_monotonic
        )
        return max(0.0, (time.monotonic() if now is None else now) - reference)

    def stale_after_seconds(self) -> float:
        """How long without a finished pass before the loop counts as stuck."""
        return 2 * self.interval_seconds + HEARTBEAT_STALE_GRACE_SECONDS


# Process-local and bounded: one record per distinct loop name, and names are fixed at the call sites.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by supervise() as lifespan starts its workers
_loops: dict[str, SupervisedLoop] = {}
# The supervised loop the running code belongs to. ``supervise`` sets it inside its own task, so every task the loop
# starts (poller lanes, task groups) inherits it and reports heartbeats to the right record.
_current_loop: ContextVar[SupervisedLoop | None] = ContextVar("agentflow_supervised_loop", default=None)


def heartbeat(interval_seconds: float = 0.0) -> None:
    """Record that the enclosing supervised loop finished a pass. A no-op outside ``supervise``.

    ``interval_seconds`` is the loop's own pause between passes; it sets when the loop counts as stale.
    """
    record = _current_loop.get()
    if record is not None:
        record.last_heartbeat_monotonic = time.monotonic()
        record.interval_seconds = max(record.interval_seconds, interval_seconds)


def report_heartbeats(now: float | None = None, *, loops: Collection[SupervisedLoop] | None = None) -> tuple[str, ...]:
    """Emit ``worker.heartbeat_age_seconds`` per supervised loop and warn once when a loop goes stale.

    Returns the names of the stale loops. Run it periodically (the lifespan's ``workers.heartbeat_monitor``).
    ``loops`` defaults to every supervised loop.
    """
    now = time.monotonic() if now is None else now
    metrics = MetricsClient.get()
    stale: list[str] = []
    for record in tuple(_loops.values() if loops is None else loops):
        age = record.heartbeat_age_seconds(now)
        metrics.gauge("worker.heartbeat_age_seconds", age, tags=[f"loop:{record.name}"], include_tenant=False)
        if age <= record.stale_after_seconds():
            if record.stale_reported:
                record.stale_reported = False
                logger.info(
                    "Worker loop finished a pass again",
                    event="worker.supervised.heartbeat_recovered",
                    data={"loop": record.name, "heartbeat_age_seconds": round(age, 3)},
                )
            continue
        stale.append(record.name)
        if not record.stale_reported:
            record.stale_reported = True
            logger.warning(
                "Worker loop has not finished a pass; it may be stuck",
                event="worker.supervised.heartbeat_stale",
                data={
                    "loop": record.name,
                    "heartbeat_age_seconds": round(age, 3),
                    "stale_after_seconds": record.stale_after_seconds(),
                    "restarts": record.restarts,
                },
            )
    return tuple(stale)


def _backoff(failures: int, *, base_seconds: float, max_seconds: float) -> float:
    if failures <= 0:
        return 0.0
    return min(max_seconds, base_seconds * (2 ** (failures - 1)))


def supervise(
    name: str,
    factory: Callable[[], Awaitable[object]],
    *,
    restart_base_seconds: float = 1.0,
    restart_max_seconds: float = 60.0,
) -> asyncio.Task[NoReturn]:
    """Start ``factory()`` as an owned task and restart it whenever it exits, until the task is cancelled.

    ``name`` is a stable dotted identifier (``workers.batch``); it names the task and keys ``supervised_tasks()``.
    Restarting forgets the loop's local state, so a factory must rebuild what it needs on each call.
    """
    record = SupervisedLoop(name=name)
    _loops[name] = record

    async def run() -> NoReturn:
        _current_loop.set(record)
        consecutive = 0
        while True:
            started = time.monotonic()
            try:
                await factory()
                error_type = "returned"
                logger.error(
                    "Supervised loop returned; restarting it",
                    event="worker.supervised.returned",
                    data={"loop": name, "restarts": record.restarts},
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — ASYNC-3: the supervisor is the loop's handler and restarts it.
                error_type = type(exc).__name__
                logger.error(
                    "Supervised loop crashed; restarting it",
                    event="worker.supervised.crashed",
                    data={"loop": name, "error_type": error_type, "restarts": record.restarts},
                    exc_info=True,
                )
            # A loop that ran for a while before failing starts its backoff over.
            consecutive = 1 if time.monotonic() - started > restart_max_seconds else consecutive + 1
            record.restarts += 1
            record.last_error_type = error_type
            record.last_restart_monotonic = time.monotonic()
            delay = _backoff(consecutive, base_seconds=restart_base_seconds, max_seconds=restart_max_seconds)
            await asyncio.sleep(delay)

    task = asyncio.create_task(run(), name=name)
    setattr(task, _SUPERVISED_MARKER, name)
    return task


def is_supervised(task: asyncio.Task[object]) -> bool:
    """True when ``task`` was started by ``supervise``."""
    return isinstance(getattr(task, _SUPERVISED_MARKER, None), str)


def supervised_tasks() -> tuple[SupervisedLoop, ...]:
    """Health records for every loop ``supervise`` has started in this process."""
    return tuple(_loops.values())


async def stop_supervised(tasks: Collection[asyncio.Task[object]], *, timeout_seconds: float) -> tuple[str, ...]:
    """Cancel every task at once and wait for all of them together, for at most ``timeout_seconds`` in total.

    Returns the names of tasks still running at the deadline (they stay cancelled; the event loop finishes them).
    One slow loop costs the shutdown one deadline, not one deadline per loop.
    """
    live = [task for task in tasks if not task.done()]
    for task in live:
        task.cancel()
    if not live:
        return ()
    done, pending = await asyncio.wait(live, timeout=timeout_seconds)
    for task in done:
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "Worker loop failed while stopping",
                event="worker.supervised.stop_failed",
                data={"loop": task.get_name(), "error_type": type(task.exception()).__name__},
            )
    still_running = tuple(sorted(task.get_name() for task in pending))
    if still_running:
        logger.warning(
            "Worker loops did not stop before the shutdown deadline",
            event="worker.supervised.stop_timeout",
            data={"loops": list(still_running), "timeout_seconds": timeout_seconds},
        )
    return still_running


@dataclass(frozen=True, slots=True)
class PerTenantPoller:
    """How one per-tenant worker polls.

    ``poll(tenant)`` does one bounded unit of work for a tenant and may return how many items it processed.
    With ``drain_while_productive``, a pass that processed anything starts the next pass immediately.
    """

    name: str
    poll: Callable[[str], Awaitable[int | None]]
    interval_seconds: float
    tenant_timeout_seconds: float
    concurrency: int
    bind_tenant_context: bool = True
    drain_while_productive: bool = False
    sleep_first: bool = False
    tenant_backoff_base_seconds: float = 30.0
    tenant_backoff_max_seconds: float = 900.0
    before_pass: Callable[[frozenset[str]], Awaitable[None]] | None = None

    def __post_init__(self) -> None:
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if self.tenant_timeout_seconds <= 0 or self.interval_seconds < 0:
            raise ValueError("timeouts must be positive and intervals non-negative")


@dataclass(slots=True)
class _TenantBackoff:
    failures: int = 0
    retry_at: float = 0.0


@dataclass(slots=True)
class _PollerState:
    backoff: dict[str, _TenantBackoff] = field(default_factory=dict)


async def _poll_one(spec: PerTenantPoller, state: _PollerState, tenant: str) -> int:
    entry = state.backoff.get(tenant)
    if entry is not None and time.monotonic() < entry.retry_at:
        return 0
    failure: str
    try:
        async with asyncio.timeout(spec.tenant_timeout_seconds):
            if spec.bind_tenant_context:
                async with tenant_context(tenant):
                    processed = await spec.poll(tenant)
            else:
                processed = await spec.poll(tenant)
    except TimeoutError:
        failure = "timeout"
        logger.warning(
            "Worker poll timed out for tenant",
            event="worker.poll.tenant_timeout",
            data={"worker": spec.name, "tenant": tenant, "timeout_seconds": spec.tenant_timeout_seconds},
        )
    except Exception as exc:  # noqa: BLE001 — ASYNC-3: one tenant's failure must not stop the other tenants.
        failure = type(exc).__name__
        logger.error(
            "Worker poll failed for tenant",
            event="worker.poll.tenant_failed",
            data={"worker": spec.name, "tenant": tenant, "error_type": failure},
            exc_info=True,
        )
    else:
        state.backoff.pop(tenant, None)
        return processed or 0
    entry = state.backoff.setdefault(tenant, _TenantBackoff())
    entry.failures += 1
    delay = _backoff(
        entry.failures, base_seconds=spec.tenant_backoff_base_seconds, max_seconds=spec.tenant_backoff_max_seconds
    )
    entry.retry_at = time.monotonic() + delay
    logger.warning(
        "Worker backs off a failing tenant",
        event="worker.poll.tenant_backoff",
        data={"worker": spec.name, "tenant": tenant, "failures": entry.failures, "retry_in_seconds": delay},
    )
    return 0


async def _lane(spec: PerTenantPoller, state: _PollerState, pending: Iterator[str]) -> int:
    processed = 0
    for name in pending:
        processed += await _poll_one(spec, state, name)
    return processed


async def run_per_tenant_poller(spec: PerTenantPoller, tenant_names: Callable[[], Collection[str]]) -> NoReturn:
    """Poll every tenant forever: bounded chunks, a timeout and failure backoff per tenant."""
    state = _PollerState()
    if spec.sleep_first:
        await asyncio.sleep(spec.interval_seconds)
    while True:
        processed = 0
        try:
            names = frozenset(tenant_names())
            for gone in set(state.backoff).difference(names):
                del state.backoff[gone]
            if spec.before_pass is not None:
                await spec.before_pass(names)
            # At most ``concurrency`` lanes share one iterator: the task count stays bounded, and a slow tenant
            # holds up only its own lane, never a whole chunk.
            pending = iter(sorted(names))
            lanes = min(spec.concurrency, len(names))
            processed = sum(await asyncio.gather(*(_lane(spec, state, pending) for _ in range(lanes))))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — ASYNC-3: a failed pass is logged and the next pass retries.
            logger.error(
                "Worker poll pass failed",
                event="worker.poll.pass_failed",
                data={"worker": spec.name, "error_type": type(exc).__name__},
                exc_info=True,
            )
        heartbeat(spec.interval_seconds)
        await asyncio.sleep(0 if processed and spec.drain_while_productive else spec.interval_seconds)


async def run_periodic(
    name: str,
    step: Callable[[], Awaitable[object]],
    *,
    interval_seconds: float,
    timeout_seconds: float | None,
    sleep_first: bool = False,
) -> NoReturn:
    """Run ``step()`` every ``interval_seconds`` forever, each run bounded by ``timeout_seconds``.

    ``timeout_seconds=None`` must be passed explicitly, and only for a step that must finish what it started (tenant
    provisioning): cutting it off midway would leave work half done. Such a step bounds itself, one page per pass.
    """
    if sleep_first:
        await asyncio.sleep(interval_seconds)
    while True:
        try:
            async with asyncio.timeout(timeout_seconds):
                await step()
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning(
                "Periodic worker step timed out",
                event="worker.periodic.timeout",
                data={"worker": name, "timeout_seconds": timeout_seconds},
            )
        except Exception as exc:  # noqa: BLE001 — ASYNC-3: a failed step is logged and the next interval retries.
            logger.error(
                "Periodic worker step failed",
                event="worker.periodic.failed",
                data={"worker": name, "error_type": type(exc).__name__},
                exc_info=True,
            )
        heartbeat(interval_seconds)
        await asyncio.sleep(interval_seconds)


__all__ = [
    "PerTenantPoller",
    "SupervisedLoop",
    "heartbeat",
    "is_supervised",
    "report_heartbeats",
    "run_per_tenant_poller",
    "run_periodic",
    "stop_supervised",
    "supervise",
    "supervised_tasks",
]
