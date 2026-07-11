from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context
from framework.identity.principal import PrincipalRef
from framework.observability.usage_context import get_usage_principal_id, get_usage_principal_type
from framework.workers.scheduled_wake_worker import ScheduledWakeWorker
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _base_wakeup(*, wakeup_id: str, attempts: int, max_attempts: int) -> dict:
    return {
        "id": wakeup_id,
        "conversation_id": "conv_123",
        "tool_call_id": "call_123",
        "note": "check in with user",
        "scheduled_seconds": 90,
        "attempts": attempts,
        "max_attempts": max_attempts,
        "funding_policy": "system",
        "principal_snapshot": None,
        "created_at": datetime.now(timezone.utc),
    }


@pytest.mark.asyncio
async def test_scheduled_wake_worker_process_success():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    wakeup = _base_wakeup(wakeup_id="wake_success", attempts=1, max_attempts=3)

    with (
        patch(
            "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
            new=AsyncMock(),
        ) as trigger_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_completed",
            new=AsyncMock(return_value=True),
        ) as mark_completed_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_retry",
            new=AsyncMock(),
        ) as mark_retry_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_failed",
            new=AsyncMock(),
        ) as mark_failed_mock,
    ):
        await worker._process_wakeup(wakeup)

    trigger_kwargs = trigger_mock.await_args.kwargs
    assert trigger_kwargs["job_id"] == "wake_success"
    assert trigger_kwargs["conversation_id"] == "conv_123"
    assert trigger_kwargs["tool_call_id"] == "call_123"
    assert trigger_kwargs["scheduled_seconds"] == 90
    assert trigger_kwargs["elapsed_seconds"] >= 90
    assert trigger_kwargs["note"] == "check in with user"
    assert trigger_kwargs["trigger_display"] == "2 minutes elapsed"
    assert trigger_kwargs["follow_up_prompt"] == "[2 minutes elapsed]\ncheck in with user"

    mark_completed_mock.assert_awaited_once_with("wake_success")
    mark_retry_mock.assert_not_awaited()
    mark_failed_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_wake_worker_rebinds_principal_for_usage_and_policy():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=canonical_test_user_id("auth0|alice"),
        kind="human",
    )
    principal = authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        tenant_name="tenant_a",
    )
    wakeup = _base_wakeup(wakeup_id="wake_principal", attempts=1, max_attempts=3)
    wakeup.update(
        funding_policy="principal",
        principal_snapshot={
            "identity": principal.identity.model_dump(mode="json", exclude_computed_fields=True),
            "credential_identity": principal.credential_identity.model_dump(mode="json", exclude_computed_fields=True),
            "delegated_actor": None,
            "required_conversation_access": "viewer",
        },
    )

    async def _assert_bound(**_kwargs):
        assert get_usage_principal_id() == identity.user_id
        assert get_usage_principal_type() == "human"

    try:
        with (
            patch(
                "framework.workers.scheduled_wake_worker.verify_conversation_access",
                new=AsyncMock(return_value=True),
            ) as verify_access,
            patch(
                "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
                new=AsyncMock(side_effect=_assert_bound),
            ),
            patch(
                "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_completed",
                new=AsyncMock(return_value=True),
            ),
        ):
            await worker._process_wakeup(wakeup)
    finally:
        clear_context()

    verify_access.assert_awaited_once_with("conv_123", identity.user_id, required_access_level="viewer")
    assert get_usage_principal_id() is None
    assert get_usage_principal_type() == "system"


@pytest.mark.asyncio
async def test_scheduled_wake_worker_fails_when_collaborator_access_was_revoked():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=canonical_test_user_id("auth0|collaborator"),
        kind="human",
    )
    wakeup = _base_wakeup(wakeup_id="wake_revoked", attempts=1, max_attempts=3)
    wakeup.update(
        funding_policy="principal",
        principal_snapshot={
            "identity": identity.model_dump(mode="json", exclude_computed_fields=True),
            "credential_identity": identity.model_dump(mode="json", exclude_computed_fields=True),
            "delegated_actor": None,
            "required_conversation_access": "viewer",
        },
    )

    with (
        patch(
            "framework.workers.scheduled_wake_worker.verify_conversation_access",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
            new=AsyncMock(),
        ) as trigger,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_failed",
            new=AsyncMock(return_value=True),
        ) as failed,
    ):
        await worker._process_wakeup(wakeup)

    trigger.assert_not_awaited()
    failed.assert_awaited_once_with(
        wakeup_id="wake_revoked",
        error_message="scheduled wakeup principal no longer has conversation access",
    )


@pytest.mark.asyncio
async def test_scheduled_wake_worker_process_retry_on_error():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    wakeup = _base_wakeup(wakeup_id="wake_retry", attempts=1, max_attempts=3)

    with (
        patch(
            "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
            new=AsyncMock(side_effect=RuntimeError("worker boom")),
        ),
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_completed",
            new=AsyncMock(),
        ) as mark_completed_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_retry",
            new=AsyncMock(return_value=True),
        ) as mark_retry_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_failed",
            new=AsyncMock(),
        ) as mark_failed_mock,
    ):
        await worker._process_wakeup(wakeup)

    mark_completed_mock.assert_not_awaited()
    mark_failed_mock.assert_not_awaited()
    mark_retry_kwargs = mark_retry_mock.await_args.kwargs
    assert mark_retry_kwargs["wakeup_id"] == "wake_retry"
    assert mark_retry_kwargs["error_message"] == "worker boom"
    assert mark_retry_kwargs["retry_at"].tzinfo is not None


@pytest.mark.asyncio
async def test_scheduled_wake_worker_retries_timed_out_follow_up():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    worker.process_timeout_seconds = 0.01
    wakeup = _base_wakeup(wakeup_id="wake_timeout", attempts=1, max_attempts=3)

    async def _slow_follow_up(**_kwargs):
        await asyncio.sleep(1)

    with (
        patch(
            "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
            new=AsyncMock(side_effect=_slow_follow_up),
        ),
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_completed",
            new=AsyncMock(),
        ) as mark_completed_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_retry",
            new=AsyncMock(return_value=True),
        ) as mark_retry_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_failed",
            new=AsyncMock(),
        ) as mark_failed_mock,
    ):
        await worker._process_wakeup(wakeup)

    mark_completed_mock.assert_not_awaited()
    mark_failed_mock.assert_not_awaited()
    mark_retry_kwargs = mark_retry_mock.await_args.kwargs
    assert mark_retry_kwargs["wakeup_id"] == "wake_timeout"
    assert mark_retry_kwargs["error_message"] == "Scheduled wake-up timed out after 0.01s"


@pytest.mark.asyncio
async def test_scheduled_wake_worker_process_terminal_failure_after_max_attempts():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    wakeup = _base_wakeup(wakeup_id="wake_failed", attempts=3, max_attempts=3)

    with (
        patch(
            "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
            new=AsyncMock(side_effect=RuntimeError("terminal boom")),
        ),
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_completed",
            new=AsyncMock(),
        ) as mark_completed_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_retry",
            new=AsyncMock(),
        ) as mark_retry_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_failed",
            new=AsyncMock(return_value=True),
        ) as mark_failed_mock,
    ):
        await worker._process_wakeup(wakeup)

    mark_completed_mock.assert_not_awaited()
    mark_retry_mock.assert_not_awaited()
    mark_failed_mock.assert_awaited_once_with(
        wakeup_id="wake_failed",
        error_message="terminal boom",
    )


@pytest.mark.asyncio
async def test_scheduled_wake_worker_poll_continues_after_status_write_failure():
    worker = ScheduledWakeWorker(tenant="tenant_a")
    first = _base_wakeup(wakeup_id="wake_retry_write_fails", attempts=1, max_attempts=3)
    second = _base_wakeup(wakeup_id="wake_second", attempts=1, max_attempts=3)

    async def _trigger(job_id: str, **_kwargs):
        if job_id == "wake_retry_write_fails":
            raise RuntimeError("follow-up failed")

    with (
        patch(
            "framework.workers.scheduled_wake_worker.claim_due_scheduled_wakeups",
            new=AsyncMock(return_value=[first, second]),
        ),
        patch(
            "framework.workers.scheduled_wake_worker._trigger_scheduled_sleep_follow_up",
            new=AsyncMock(side_effect=_trigger),
        ) as trigger_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_retry",
            new=AsyncMock(side_effect=RuntimeError("retry write failed")),
        ),
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_completed",
            new=AsyncMock(return_value=True),
        ) as mark_completed_mock,
        patch(
            "framework.workers.scheduled_wake_worker.mark_scheduled_wakeup_failed",
            new=AsyncMock(),
        ),
    ):
        await worker.poll()

    assert [call.kwargs["job_id"] for call in trigger_mock.await_args_list] == [
        "wake_retry_write_fails",
        "wake_second",
    ]
    mark_completed_mock.assert_awaited_once_with("wake_second")
