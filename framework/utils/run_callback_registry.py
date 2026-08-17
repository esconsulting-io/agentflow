"""Where to deliver a run's terminal outcome, held until the run terminates.

A caller that does not hold its request open supplies a callback URL and a
per-run HMAC secret when it starts the turn. The run then executes detached,
possibly for a long time, and the delivery details have to survive until it
finishes — on whichever worker happens to finalise it, which is not
necessarily the one that accepted the request.

**Why this is not stored on the run row.** The obvious home is
``conversation_runs.extra_metadata``, and it is the wrong one:
``_conversation_run_to_response`` returns run metadata verbatim, so the signing
key for a run's callback would be readable by anyone who can read the
conversation. A signature that its audience can forge proves nothing. Keeping
the pair out of the durable conversation model entirely is simpler to reason
about than redacting it at each serializer, where the next serializer someone
writes reintroduces the leak.

Entries are TTL'd to the hard-ceiling duration, matching
``detached_run_state``: a run cannot outlive its ceiling, so neither should its
delivery details, and an abandoned run reclaims its own key without cleanup.

Redis loss degrades to no delivery rather than to a wrong delivery. That is the
safe direction — a caller waiting on a callback that never arrives falls back to
its own deadline, whereas a caller woken by an unsigned or misdirected callback
has been told something false. Deliveries in flight are unaffected: the
terminal path reads this registry once and hands the details to a durable
outbox row, so a Redis flush after that point cannot lose the delivery.

**There is deliberately no in-process fallback.** An earlier version kept a
per-process dict for deployments without Redis. It was wrong in exactly the
case it existed to cover: the worker that finalises a run is frequently not the
one that accepted it — the stale-run reaper runs on whichever replica sweeps
first — so the registration was invisible to the process that needed it, and
the run went undelivered anyway. It also grew without bound, since a run that
never terminalises never removes its entry. A fallback that fails precisely
when it is needed is worse than none: it converts a loud, single, greppable
failure into a silent one that looks like resilience.

A failed registration is therefore terminal for that turn's callback, and is
logged and counted so it is visible rather than inferred. The caller still has
its own deadline, so the cost is latency, not correctness.
"""

from __future__ import annotations

import json

from config.settings import settings
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.utils.redis_pool import redis_key_segment

logger = get_logger()

_KEY_NAMESPACE = redis_key_segment(settings.ENVIRONMENT)
_KEY_PREFIX = f"agentflow:{_KEY_NAMESPACE}:run_callback:"

_TTL_SECONDS = max(1, int(settings.DETACHED_RUN_HARD_CEILING_SECONDS))


def _key(run_id: str) -> str:
    return f"{_KEY_PREFIX}{run_id}"


class RedisUnavailableError(RuntimeError):
    """Raised when there is no shared Redis client to hold a registration.

    ``get_shared_redis()`` returns ``None`` for a deployment with Redis
    unconfigured or unreachable, and reaching for an attribute on that ``None``
    raised an ``AttributeError`` that the handlers below caught alongside
    genuine Redis faults. That reported the single most likely
    misconfiguration — Redis not wired up at all — as an anonymous registration
    failure with a ``NoneType`` traceback. Naming it makes the log line say
    what an operator actually has to fix.
    """


async def _get_redis():
    from framework.utils.redis_pool import get_shared_redis

    redis = await get_shared_redis()
    if redis is None:
        raise RedisUnavailableError("No shared Redis client is configured; run callbacks cannot be registered")
    return redis


async def register_run_callback(run_id: str, *, url: str, secret: str) -> bool:
    """Record where this run's terminal outcome should be delivered.

    Returns whether the registration is durable. The caller needs that answer
    rather than a silent best-effort: a request that asked for a callback is
    told either "accepted, stop waiting" or nothing of the sort, and it can
    only be told the former once the destination is actually recorded.
    """
    if not run_id:
        raise ValueError("run_id is required to register a completion callback")
    payload = json.dumps({"url": url, "secret": secret}, separators=(",", ":"))
    try:
        redis = await _get_redis()
        await redis.set(_key(run_id), payload, ex=_TTL_SECONDS)
    except Exception:  # noqa: BLE001 — registry loss degrades to no delivery, never a wrong one
        # Swallowed rather than raised: the turn itself is valid and should run.
        # Logged at error, not warning, because a caller that asked for a
        # callback is about to be handled as one that did not get one.
        logger.error(
            f"Failed to register completion callback for run {run_id}; this turn will not be delivered",
            event="run_callback.register_failed",
            data={"run_id": run_id},
            exc_info=True,
        )
        safe_increment("run_callback.register_failed")
        return False
    return True


async def read_run_callback(run_id: str) -> dict[str, str] | None:
    """Read this run's delivery details without consuming them.

    Deliberately not read-and-clear. An earlier version used ``GETDEL`` for
    duplicate protection, but the terminal compare-and-set already provides
    that completely — exactly one caller ever observes the transition, so only
    one can reach this function for a given run. What ``GETDEL`` did buy was a
    durability hole: a failure between clearing the key and committing the
    outbox row left the run terminal, the destination gone, and nothing to
    retry from. Clearing after the row commits closes it.
    """
    if not run_id:
        return None
    raw: str | None = None
    try:
        redis = await _get_redis()
        raw = await redis.get(_key(run_id))
    except Exception:  # noqa: BLE001 — see module docstring
        logger.error(
            f"Failed to read completion callback for run {run_id}; this turn will not be delivered",
            event="run_callback.read_failed",
            data={"run_id": run_id},
            exc_info=True,
        )
        safe_increment("run_callback.read_failed")
    if raw is None:
        return None

    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning(
            f"Discarding malformed completion callback entry for run {run_id}",
            event="run_callback.malformed",
            data={"run_id": run_id},
        )
        return None
    url = decoded.get("url")
    secret = decoded.get("secret")
    if not isinstance(url, str) or not isinstance(secret, str) or not url or not secret:
        logger.warning(
            f"Discarding incomplete completion callback entry for run {run_id}",
            event="run_callback.incomplete",
            data={"run_id": run_id},
        )
        return None
    return {"url": url, "secret": secret}


async def clear_run_callback(run_id: str) -> None:
    """Drop a run's delivery details without delivering."""
    if not run_id:
        return
    try:
        redis = await _get_redis()
        await redis.delete(_key(run_id))
    except Exception:  # noqa: BLE001 — the TTL reclaims the key regardless
        logger.debug(f"Failed to clear completion callback for run {run_id}")
