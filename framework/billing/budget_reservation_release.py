"""Durable release of request-time budget reservations after usage persistence."""

from __future__ import annotations

from typing import Any

from config.settings import (
    AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS,
    AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS,
    REDIS_URL,
)
from framework.billing.execution_charges import require_exact_string
from framework.budget.escrow import create_budget_redis_client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

BUDGET_RESERVATION_METADATA_KEY = "budget_reservation_release"
_BUDGET_KEY_TTL = 32 * 86400
_RELEASE_REDIS_MAX_CONNECTIONS = 1


class BudgetReservationReleaseError(RuntimeError):
    """A reservation release could not be completed and must be retried."""


def budget_reservation_release_payload(usage_event: Any) -> dict[str, Any] | None:
    """Project non-secret reservation identities from a completed usage event."""
    marker = usage_event.metadata.get(BUDGET_RESERVATION_METADATA_KEY)
    if marker is None:
        return None
    if not isinstance(marker, dict):
        raise ValueError("Budget reservation release metadata must be an object")
    raw_reservations = marker.get("budget_reservations", [])
    if not isinstance(raw_reservations, list):
        raise ValueError("Budget reservation release budget_reservations must be a list")
    reservations: list[dict[str, str]] = []
    for raw in raw_reservations:
        if not isinstance(raw, dict):
            raise ValueError("Budget reservation release entry must be an object")
        reservations.append(
            {
                "key": require_exact_string(raw.get("key"), field_name="budget reservation key"),
                "reservation_id": require_exact_string(
                    raw.get("reservation_id"), field_name="budget reservation reservation_id"
                ),
            }
        )
    if not reservations:
        return None
    return {
        "usage_event_key": usage_event.usage_event_key,
        "provider": usage_event.provider,
        "model_name": usage_event.model_name,
        "reservations": reservations,
    }


async def release_budget_reservations(payload: dict[str, Any]) -> None:
    """Idempotently release durable non-secret Redis lease identities."""
    raw_reservations = payload.get("reservations")
    if not isinstance(raw_reservations, list) or not raw_reservations:
        raise ValueError("Budget reservation release payload requires reservations")
    if not REDIS_URL:
        raise BudgetReservationReleaseError("Budget Redis is unavailable for reservation release")

    from framework.utils.redis_pool import close_redis_client

    redis_client: Any = create_budget_redis_client(
        REDIS_URL,
        max_connections=_RELEASE_REDIS_MAX_CONNECTIONS,
        pool_wait_seconds=AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS / 1000,
        socket_timeout_seconds=AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS / 1000,
    )
    try:
        for raw in raw_reservations:
            if not isinstance(raw, dict):
                raise ValueError("Budget reservation release entry must be an object")
            key = require_exact_string(raw.get("key"), field_name="budget reservation key")
            reservation_id = require_exact_string(
                raw.get("reservation_id"), field_name="budget reservation reservation_id"
            )
            released = await redis_client.eval(
                """
                local amount = redis.call('GET', KEYS[2])
                if not amount then return 0 end
                if amount == 'released' then return 1 end
                local current = tonumber(redis.call('GET', KEYS[1]) or '0') - tonumber(amount)
                if current <= 0 then
                  redis.call('DEL', KEYS[1])
                else
                  redis.call('SET', KEYS[1], current, 'EX', tonumber(ARGV[1]))
                end
                redis.call('SET', KEYS[2], 'released', 'EX', tonumber(ARGV[1]))
                return 1
                """,
                2,
                key,
                f"{key}:lease:{reservation_id}",
                _BUDGET_KEY_TTL,
            )
            if not bool(int(released)):
                # No lease key means there is no held capacity to give back:
                # it already expired, or a previous release drained the
                # counter. Retrying cannot conjure one, and the reservation is
                # a hold rather than a charge, so this is a completed no-op.
                logger.warning(
                    f"Budget reservation lease was already gone for usage_event_key="
                    f"{payload.get('usage_event_key')!r}; release is a no-op",
                    event="llm.budget_reservation.lease_absent",
                    data={
                        "usage_event_key": payload.get("usage_event_key"),
                        "provider": payload.get("provider"),
                        "model_name": payload.get("model_name"),
                        "budget_key": key,
                    },
                )
    finally:
        await close_redis_client(redis_client)


__all__ = [
    "BUDGET_RESERVATION_METADATA_KEY",
    "BudgetReservationReleaseError",
    "budget_reservation_release_payload",
    "release_budget_reservations",
]
