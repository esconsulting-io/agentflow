"""Encrypted, run-bound PostgreSQL destinations recorded before callback acceptance.

A terminal run transition atomically creates its outbox delivery (migration 0395).
Redis is read only for registrations accepted by older workers, for at most their
original hard-ceiling TTL; it is never a fallback for new registration failures.
Those legacy registrations retain their old crash/outage limitations until drained.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from redis.exceptions import RedisError
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.config.settings import settings
from agentflow_core.database.connection import get_database
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.encryption import get_encryption_service
from agentflow_core.utils.redis_pool import get_shared_redis, redis_key_segment

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

_KEY_NAMESPACE = redis_key_segment(settings.ENVIRONMENT)
_KEY_PREFIX = f"agentflow:{_KEY_NAMESPACE}:run_callback:"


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
        raise RedisUnavailableError("No shared Redis client is configured for pre-upgrade callbacks")
    return redis


async def register_run_callback(run_id: str, *, url: str, secret: str, session: AsyncSession | None = None) -> bool:
    """Record where this run's terminal outcome should be delivered.

    Returns whether the PostgreSQL registration committed. The caller needs that answer
    rather than a silent best-effort: a request that asked for a callback is
    told either "accepted, stop waiting" or that the callback is unavailable,
    and it can only be told the former once the destination is actually
    recorded. A caller that passes ``session`` joins its open transaction, so
    ``True`` means recorded in that transaction: the caller must commit before
    it answers "accepted".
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
    try:
        async with write_scope(await get_database(), session) as scoped:
            # Same lock order as terminal CAS: run, then private destination.
            run = (
                (
                    await scoped.execute(
                        sa.text("""
                SELECT status,message_id FROM conversation_runs WHERE id=:run FOR UPDATE
            """),
                        {"run": run_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if run is None or not run["message_id"]:
                return False
            existing = (
                (
                    await scoped.execute(
                        sa.text("""
                SELECT callback_url,secret_enc FROM conversation_run_callbacks WHERE run_id=:run
            """),
                        {"run": run_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if (
                    existing["callback_url"] != url
                    or decrypt_run_callback_secret(run_id, existing["secret_enc"]) != secret
                ):
                    raise ValueError("A run callback destination is immutable")
                return True
            if run["status"] not in {"queued", "running", "waiting_for_user"}:
                return False
            await scoped.execute(
                sa.text("""
                INSERT INTO conversation_run_callbacks(run_id,callback_url,secret_enc) VALUES(:run,:url,:secret)
            """),
                {"run": run_id, "url": url, "secret": secret_enc},
            )
    except SQLAlchemyError:
        logger.error(
            "Failed to persist completion callback; the turn is refused",
            event="run_callback.register_failed",
            data={"run_id": run_id},
            exc_info=True,
        )
        safe_increment("run_callback.register_failed")
        return False
    return True


async def read_run_callback_for_testing(run_id: str, *, session: AsyncSession | None = None) -> dict[str, str] | None:
    """Inspect a pending durable destination without exposing it on the run model."""
    async with session_scope(await get_database(), session) as scoped:
        row = (
            (
                await scoped.execute(
                    sa.text("""
            SELECT callback_url,secret_enc FROM conversation_run_callbacks WHERE run_id=:run AND outbox_id IS NULL
        """),
                    {"run": run_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    return {"url": row["callback_url"], "secret_enc": row["secret_enc"]} if row else None


async def read_callback_delivery(
    run_id: str, *, session: AsyncSession | None = None
) -> tuple[str | None, dict[str, Any] | None] | None:
    """None means legacy/unregistered; a durable destination may not yet be terminal.

    A delivered outbox row is absent but its stable identity remains, preventing
    a post-commit notifier or repeated finalizer from creating a second delivery.
    """
    async with session_scope(await get_database(), session) as scoped:
        row = (
            (
                await scoped.execute(
                    sa.text("""
            SELECT c.outbox_id,o.payload FROM conversation_run_callbacks c
            LEFT JOIN persistence_outbox o ON o.id=c.outbox_id WHERE c.run_id=:run
        """),
                    {"run": run_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    return (str(row["outbox_id"]) if row["outbox_id"] is not None else None, row["payload"]) if row else None


async def read_legacy_run_callback(run_id: str) -> dict[str, str] | None:
    """Read this run's delivery details without consuming them.

    Legacy only. Returns ``{"url", "secret_enc"}`` with the secret still encrypted, or
    no value for refused plaintext entries. Refusal leaves the original key intact.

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
    if "secret" in decoded:
        logger.warning(
            "Legacy plaintext callback registration refused; operator review required",
            event="run_callback.plaintext_registration_refused",
            data={"run_id": run_id},
        )
        return None
    secret_value = decoded.get("secret_enc")
    if not isinstance(url, str) or not isinstance(secret_value, str) or not url or not secret_value:
        logger.warning(
            f"Discarding incomplete completion callback entry for run {run_id}",
            event="run_callback.incomplete",
            data={"run_id": run_id},
        )
        return None
    return {"url": url, "secret_enc": secret_value}


async def clear_legacy_run_callback(run_id: str) -> None:
    """Drop a run's delivery details without delivering."""
    if not run_id:
        return
    try:
        redis = await _require_redis()
        await redis.delete(_key(run_id))
    except _REGISTRY_ERRORS as exc:  # the TTL reclaims the key regardless
        logger.debug(
            "Failed to clear completion callback",
            event="run_callback.clear_failed",
            data={"run_id": run_id, **exception_log_data(exc)},
        )
