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

**The secret is stored encrypted.** It is AES-GCM encrypted under
``ENCRYPTION_KEY`` with the run id as associated data before it reaches Redis,
travels to the outbox in that form, and is decrypted only by the delivery
handler at the moment it signs. Binding to the run id means an entry copied
under another run's key fails to decrypt instead of signing that run's
callback. Without a configured key a registration is refused rather than
stored in plain text.

Entries are TTL'd to the hard-ceiling duration, matching
``detached_run_state``: a run cannot outlive its ceiling, so neither should its
delivery details, and an abandoned run reclaims its own key without cleanup.

Redis loss degrades to no delivery rather than to a wrong delivery. That is the
safe direction — a caller waiting on a callback that never arrives falls back to
its own deadline, whereas a caller woken by an unsigned or misdirected callback
has been told something false. Deliveries in flight are unaffected: the
terminal path reads this registry once and hands the details to a durable
outbox row, so a Redis flush after that point cannot lose the delivery.

**There is no in-process fallback.** The worker that finalises a run is often
not the one that accepted it — the stale-run reaper runs on whichever replica
sweeps first — so a per-process registration would be invisible exactly where
it is needed, while looking like resilience. A per-process map would also grow
without bound, since a run that never terminalises never removes its entry.

A failed registration is therefore terminal for that turn's callback, and is
logged and counted so it is visible rather than inferred. The caller still has
its own deadline, so the cost is latency, not correctness.
"""

from __future__ import annotations

import json
from typing import Any

from redis.exceptions import RedisError

from config.settings import settings
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.utils.encryption import get_encryption_service
from framework.utils.redis_pool import get_shared_redis, redis_key_segment

logger = get_logger()

_KEY_NAMESPACE = redis_key_segment(settings.ENVIRONMENT)
_KEY_PREFIX = f"agentflow:{_KEY_NAMESPACE}:run_callback:"

_TTL_SECONDS = max(1, int(settings.DETACHED_RUN_HARD_CEILING_SECONDS))


def _key(run_id: str) -> str:
    return f"{_KEY_PREFIX}{run_id}"


def _associated_data(run_id: str) -> bytes:
    return run_id.encode("utf-8")


class CallbackSecretUndecryptableError(ValueError):
    """A stored callback secret does not decrypt for this run.

    Raised for a wrong key, a tampered ciphertext, or a ciphertext bound to a
    different run. Retrying cannot change the outcome.
    """


def decrypt_run_callback_secret(run_id: str, secret_enc: str) -> str:
    """Return the signing secret that ``register_run_callback`` encrypted for *run_id*.

    A missing or malformed ``ENCRYPTION_KEY`` raises the service's own
    ``ValueError``, which is configuration rather than a property of the
    ciphertext; every decryption failure raises ``CallbackSecretUndecryptableError``.
    """
    if not run_id or not secret_enc:
        raise ValueError("run_id and secret_enc are required to decrypt a completion callback secret")
    encryption = get_encryption_service()
    try:
        return encryption.decrypt(secret_enc, associated_data=_associated_data(run_id))
    except ValueError:
        raise CallbackSecretUndecryptableError(
            f"Completion callback secret for run {run_id} does not decrypt"
        ) from None


class RedisUnavailableError(RuntimeError):
    """There is no shared Redis client to hold a registration.

    ``get_shared_redis()`` returns ``None`` when Redis is unconfigured or its URL
    is invalid. This is a named error so the failure log names that
    misconfiguration instead of showing a generic Redis fault.
    """


_REGISTRY_ERRORS = (RedisError, RedisUnavailableError)


async def _require_redis() -> Any:
    redis = await get_shared_redis()
    if redis is None:
        raise RedisUnavailableError("No shared Redis client is configured; run callbacks cannot be registered")
    return redis


async def register_run_callback(run_id: str, *, url: str, secret: str) -> bool:
    """Record where this run's terminal outcome should be delivered.

    Returns whether the registration is durable. The caller needs that answer
    rather than a silent best-effort: a request that asked for a callback is
    told either "accepted, stop waiting" or that the callback is unavailable,
    and it can only be told the former once the destination is actually
    recorded.
    """
    if not run_id:
        raise ValueError("run_id is required to register a completion callback")
    if not secret:
        raise ValueError("secret is required to register a completion callback")
    try:
        encryption = get_encryption_service()
    except ValueError as exc:  # EncryptionService refuses to construct when ENCRYPTION_KEY is unset or malformed
        logger.error(
            f"Cannot encrypt the completion callback secret for run {run_id}; the turn is refused",
            event="run_callback.encryption_unavailable",
            data={"run_id": run_id, "error": str(exc)},
        )
        safe_increment("run_callback.encryption_unavailable")
        return False
    secret_enc = encryption.encrypt(secret, associated_data=_associated_data(run_id))
    payload = json.dumps({"url": url, "secret_enc": secret_enc}, separators=(",", ":"))
    try:
        redis = await _require_redis()
        await redis.set(_key(run_id), payload, ex=_TTL_SECONDS)
    except _REGISTRY_ERRORS:  # reported to the caller as False, which fails the turn with 503
        logger.error(
            f"Failed to register completion callback for run {run_id}; the turn is refused",
            event="run_callback.register_failed",
            data={"run_id": run_id},
            exc_info=True,
        )
        safe_increment("run_callback.register_failed")
        return False
    return True


async def read_run_callback(run_id: str) -> dict[str, str] | None:
    """Read this run's delivery details without consuming them.

    Returns ``{"url", "secret_enc"}`` with the secret still encrypted, or
    ``{"url", "secret"}`` for an entry that holds it in plain text.

    Reading does not clear the key: clearing before the outbox row commits would
    lose the destination on a failure in between. The caller clears it after the
    commit. Duplicate delivery is already prevented by the terminal
    compare-and-set, which lets exactly one caller reach this for a given run.
    """
    if not run_id:
        return None
    raw: str | None = None
    try:
        redis = await _require_redis()
        raw = await redis.get(_key(run_id))
    except _REGISTRY_ERRORS:  # see module docstring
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
        decoded = None
    if not isinstance(decoded, dict):
        logger.warning(
            f"Discarding malformed completion callback entry for run {run_id}",
            event="run_callback.malformed",
            data={"run_id": run_id},
        )
        return None
    url = decoded.get("url")
    # Entries without ``secret_enc`` carry the secret in plain text under ``secret``; they are still delivered.
    secret_field = "secret_enc" if "secret_enc" in decoded else "secret"
    secret_value = decoded.get(secret_field)
    if not isinstance(url, str) or not isinstance(secret_value, str) or not url or not secret_value:
        logger.warning(
            f"Discarding incomplete completion callback entry for run {run_id}",
            event="run_callback.incomplete",
            data={"run_id": run_id},
        )
        return None
    return {"url": url, secret_field: secret_value}


async def clear_run_callback(run_id: str) -> None:
    """Drop a run's delivery details without delivering."""
    if not run_id:
        return
    try:
        redis = await _require_redis()
        await redis.delete(_key(run_id))
    except _REGISTRY_ERRORS as exc:  # the TTL reclaims the key regardless
        logger.debug(f"Failed to clear completion callback for run {run_id}: {exc}")
