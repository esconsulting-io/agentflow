"""
Scheduled wake worker for durable agent sleep/wake execution.

Can be run as:
    TENANT=acme-corp uv run python -m framework.workers.scheduled_wake_worker
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import os
from typing import Any

from framework.batch.processor import _trigger_scheduled_sleep_follow_up
from framework.context.tool_context import clear_context, set_auth_principal, set_tenant_context
from framework.database.connection import set_current_tenant, validate_tenant_name
from framework.identity.principal import AuthenticatedPrincipal, DelegatedActor, PrincipalRef
from framework.logging.enhanced_logger import get_logger
from framework.scheduling.store import (
    WAKEUP_CONVERSATION_ACCESS_LEVEL,
    claim_due_scheduled_wakeups,
    mark_scheduled_wakeup_completed,
    mark_scheduled_wakeup_failed,
    mark_scheduled_wakeup_retry,
)
from framework.services.access_control_service import verify_conversation_access
from framework.workers.base import PollingWorker

logger = get_logger()


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default

    value = int(raw)
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _format_duration(seconds: int) -> str:
    if seconds < 60:
        unit = "second" if seconds == 1 else "seconds"
        return f"{seconds} {unit}"
    if seconds < 3600:
        minutes = (seconds + 59) // 60
        unit = "minute" if minutes == 1 else "minutes"
        return f"{minutes} {unit}"
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if minutes == 0:
        unit = "hour" if hours == 1 else "hours"
        return f"{hours} {unit}"
    hour_unit = "hour" if hours == 1 else "hours"
    minute_unit = "minute" if minutes == 1 else "minutes"
    return f"{hours} {hour_unit} {minutes} {minute_unit}"


def _coerce_utc_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class ScheduledWakeWorker(PollingWorker):
    """Poll and execute due scheduled wake-ups for one tenant."""

    def __init__(self, tenant: str | None = None):
        super().__init__(tenant)
        self.tenant = validate_tenant_name(self.tenant)
        self.poll_interval = _int_env("SCHEDULED_WAKE_POLL_INTERVAL_SECONDS", default=5, minimum=1)
        self.claim_limit = _int_env("SCHEDULED_WAKE_CLAIM_LIMIT", default=25, minimum=1)
        self.claim_lease_seconds = _int_env("SCHEDULED_WAKE_CLAIM_LEASE_SECONDS", default=900, minimum=30)
        self.process_timeout_seconds = _int_env("SCHEDULED_WAKE_PROCESS_TIMEOUT_SECONDS", default=600, minimum=1)
        self.retry_base_seconds = _int_env("SCHEDULED_WAKE_RETRY_BASE_SECONDS", default=30, minimum=1)
        self.retry_max_seconds = _int_env("SCHEDULED_WAKE_RETRY_MAX_SECONDS", default=300, minimum=1)

    async def setup(self) -> None:
        # Bind both tenant ContextVars: the DB-routing one
        # (``set_current_tenant``) so this worker's own queries are tenant
        # scoped, and the tool-execution one (``set_tenant_context``) so the
        # woken agent run triggered via ``_trigger_scheduled_sleep_follow_up``
        # — which inherits this ambient context rather than re-binding it —
        # resolves tenant-scoped reads (``ResultCache``) instead of failing
        # closed. There is no user principal for a tenant background worker.
        set_current_tenant(self.tenant)
        set_tenant_context(self.tenant)

    async def teardown(self) -> None:
        # ``clear_context`` resets every request ContextVar and also calls
        # ``set_current_tenant(None)``, so it symmetrically unwinds both vars
        # bound in ``setup`` at the worker boundary.
        clear_context()

    async def poll(self) -> None:
        wakeups = await claim_due_scheduled_wakeups(
            limit=self.claim_limit,
            lease_seconds=self.claim_lease_seconds,
        )
        if not wakeups:
            logger.debug(f"No due scheduled wake-ups for tenant '{self.tenant}'")
            return

        logger.info(
            f"Claimed {len(wakeups)} scheduled wake-up(s) for tenant '{self.tenant}'",
            data={"tenant": self.tenant, "claimed_count": len(wakeups)},
        )
        for wakeup in wakeups:
            try:
                await self._process_wakeup(wakeup)
            except Exception as exc:  # noqa: BLE001 — one bad status write must not strand the batch
                logger.error(
                    "Scheduled wake-up processing failed outside item handler",
                    data={
                        "tenant": self.tenant,
                        "wakeup_id": wakeup.get("id"),
                        "conversation_id": wakeup.get("conversation_id"),
                        "error": str(exc),
                    },
                )

    def _retry_delay_seconds(self, attempts: int) -> float:
        attempt_number = max(1, attempts)
        return min(
            self.retry_base_seconds * 2 ** (attempt_number - 1),
            self.retry_max_seconds,
        )

    async def _process_wakeup(self, wakeup: dict[str, Any]) -> None:
        # Fields are guaranteed NOT NULL + CHECK-constrained at the DB layer
        # and validated at write time by the sleep tool. Direct access is safe.
        wakeup_id: str = wakeup["id"]
        conversation_id: str = wakeup["conversation_id"]
        tool_call_id: str = wakeup["tool_call_id"]
        note: str = wakeup["note"]
        scheduled_seconds: int = wakeup["scheduled_seconds"]
        attempts: int = wakeup["attempts"]
        max_attempts: int = wakeup["max_attempts"]
        created_at = _coerce_utc_datetime(wakeup["created_at"], "created_at")

        try:
            principal_access_valid = await self._bind_wakeup_principal(wakeup)
            if not principal_access_valid:
                error_message = "scheduled wakeup principal no longer has conversation access"
                failed = await mark_scheduled_wakeup_failed(
                    wakeup_id=wakeup_id,
                    error_message=error_message,
                )
                if not failed:
                    raise RuntimeError(f"Failed to mark scheduled wakeup '{wakeup_id}' as access-revoked")
                logger.warning(
                    "Scheduled wake-up abandoned because principal access was revoked",
                    data={
                        "tenant": self.tenant,
                        "wakeup_id": wakeup_id,
                        "conversation_id": conversation_id,
                        "error": error_message,
                    },
                )
                return
            elapsed_seconds = max(
                scheduled_seconds,
                int((datetime.now(timezone.utc) - created_at).total_seconds()),
            )
            elapsed = _format_duration(elapsed_seconds)
            prompt = f"[{elapsed} elapsed]\n{note}" if note else f"[{elapsed} elapsed]"

            await asyncio.wait_for(
                _trigger_scheduled_sleep_follow_up(
                    job_id=wakeup_id,
                    conversation_id=conversation_id,
                    tool_call_id=tool_call_id,
                    scheduled_seconds=scheduled_seconds,
                    elapsed_seconds=elapsed_seconds,
                    note=note,
                    trigger_display=f"{elapsed} elapsed",
                    follow_up_prompt=prompt,
                ),
                timeout=self.process_timeout_seconds,
            )

            completed = await mark_scheduled_wakeup_completed(wakeup_id)
            if not completed:
                raise RuntimeError(f"Failed to mark scheduled wakeup '{wakeup_id}' as completed")

            logger.info(
                "Scheduled wake-up completed",
                data={
                    "tenant": self.tenant,
                    "wakeup_id": wakeup_id,
                    "conversation_id": conversation_id,
                    "attempts": attempts,
                },
            )
        except Exception as exc:
            error_message = (
                f"Scheduled wake-up timed out after {self.process_timeout_seconds}s"
                if isinstance(exc, TimeoutError)
                else str(exc)
            )
            if attempts >= max_attempts:
                failed = await mark_scheduled_wakeup_failed(
                    wakeup_id=wakeup_id,
                    error_message=error_message,
                )
                if not failed:
                    raise RuntimeError(f"Failed to mark scheduled wakeup '{wakeup_id}' as terminally failed") from exc

                logger.error(
                    "Scheduled wake-up failed permanently",
                    data={
                        "tenant": self.tenant,
                        "wakeup_id": wakeup_id,
                        "conversation_id": conversation_id,
                        "attempts": attempts,
                        "max_attempts": max_attempts,
                        "error": error_message,
                    },
                )
                return

            retry_delay = self._retry_delay_seconds(attempts)
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=retry_delay)
            rescheduled = await mark_scheduled_wakeup_retry(
                wakeup_id=wakeup_id,
                retry_at=retry_at,
                error_message=error_message,
            )
            if not rescheduled:
                raise RuntimeError(f"Failed to reschedule scheduled wakeup '{wakeup_id}' after error") from exc

            logger.warning(
                "Scheduled wake-up retry scheduled",
                data={
                    "tenant": self.tenant,
                    "wakeup_id": wakeup_id,
                    "conversation_id": conversation_id,
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                    "retry_delay_seconds": retry_delay,
                    "error": error_message,
                },
            )
        finally:
            set_auth_principal(None)
            set_tenant_context(self.tenant)

    async def _bind_wakeup_principal(self, wakeup: dict[str, Any]) -> bool:
        funding_policy = wakeup.get("funding_policy")
        snapshot = wakeup.get("principal_snapshot")
        if funding_policy == "system":
            if snapshot is not None:
                raise ValueError("system-funded scheduled wakeup must not contain principal_snapshot")
            set_auth_principal(None)
            set_tenant_context(self.tenant)
            return True
        if funding_policy != "principal" or not isinstance(snapshot, dict):
            raise ValueError("principal-funded scheduled wakeup requires a principal_snapshot object")

        identity = PrincipalRef.model_validate(snapshot.get("identity"))
        credential_payload = snapshot.get("credential_identity")
        actor_payload = snapshot.get("delegated_actor")
        required_access = snapshot.get("required_conversation_access")
        if required_access != WAKEUP_CONVERSATION_ACCESS_LEVEL:
            raise ValueError("principal-funded scheduled wakeup has invalid conversation access policy")
        principal = AuthenticatedPrincipal(
            identity=identity,
            credential_identity=(
                PrincipalRef.model_validate(credential_payload) if credential_payload is not None else None
            ),
            delegated_actor=DelegatedActor.model_validate(actor_payload) if actor_payload is not None else None,
            tenant_name=self.tenant,
            token_use="scheduled_wakeup",
        )
        has_access = await verify_conversation_access(
            wakeup["conversation_id"],
            principal.user_id,
            required_access_level=required_access,
        )
        if not has_access:
            return False

        set_auth_principal(principal)
        set_tenant_context(self.tenant)
        return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scheduled Wake Worker")
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Maximum number of poll iterations (default: run forever)",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=None,
        help="Override poll interval in seconds",
    )
    args = parser.parse_args()

    worker = ScheduledWakeWorker()
    if args.max_iterations is not None:
        worker.max_iterations = args.max_iterations
    if args.poll_interval is not None:
        if args.poll_interval < 1:
            raise ValueError("--poll-interval must be >= 1")
        worker.poll_interval = args.poll_interval
    worker.run_sync()
