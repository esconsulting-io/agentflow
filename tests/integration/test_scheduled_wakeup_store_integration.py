from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest

from framework.scheduling.store import (
    SCHEDULED_WAKEUP_STATUS_CANCELLED,
    SCHEDULED_WAKEUP_STATUS_COMPLETED,
    SCHEDULED_WAKEUP_STATUS_FAILED,
    cancel_scheduled_wakeup,
    claim_due_scheduled_wakeups,
    create_scheduled_wakeup,
    get_scheduled_wakeup,
    list_scheduled_wakeups_for_conversation,
    mark_scheduled_wakeup_completed,
    mark_scheduled_wakeup_failed,
    mark_scheduled_wakeup_retry,
)
from framework.services.conversation_service import ConversationService


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
@pytest.mark.asyncio
async def test_scheduled_wakeup_store_lifecycle_contract():
    conv = await ConversationService.create_conversation(
        title="Scheduled wakeup lifecycle test",
    )
    conversation_id = conv.id

    async def _claim_wakeup_or_fail(wakeup_id: str) -> dict:
        claimed_rows = await claim_due_scheduled_wakeups(limit=1000, lease_seconds=900)
        claimed = next((row for row in claimed_rows if row["id"] == wakeup_id), None)
        assert claimed is not None, f"Expected wakeup '{wakeup_id}' to be claimed"
        return claimed

    try:
        # 1) Create -> claim -> retry -> claim -> complete
        wakeup_complete = f"wake_complete_{uuid.uuid4().hex[:8]}"
        await create_scheduled_wakeup(
            wakeup_id=wakeup_complete,
            conversation_id=conversation_id,
            tool_call_id="call_complete",
            note="complete after retry",
            scheduled_seconds=10,
            run_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            max_attempts=5,
            funding_policy="system",
        )
        created_complete = await get_scheduled_wakeup(
            wakeup_id=wakeup_complete,
            conversation_id=conversation_id,
        )
        assert created_complete is not None
        assert created_complete["note"] == "complete after retry"

        first_claim = await _claim_wakeup_or_fail(wakeup_complete)
        assert first_claim["attempts"] == 1
        assert first_claim["note"] == "complete after retry"

        retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert await mark_scheduled_wakeup_retry(
            wakeup_id=wakeup_complete,
            retry_at=retry_at,
            error_message="temporary issue",
        )

        second_claim = await _claim_wakeup_or_fail(wakeup_complete)
        assert second_claim["attempts"] == 2
        assert await mark_scheduled_wakeup_completed(wakeup_complete)
        assert not await cancel_scheduled_wakeup(
            wakeup_id=wakeup_complete,
            conversation_id=conversation_id,
            reason="completed rows cannot be cancelled",
        )

        # 2) Create -> claim -> fail terminally
        wakeup_failed = f"wake_failed_{uuid.uuid4().hex[:8]}"
        await create_scheduled_wakeup(
            wakeup_id=wakeup_failed,
            conversation_id=conversation_id,
            tool_call_id="call_failed",
            note="fail me",
            scheduled_seconds=10,
            run_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            max_attempts=3,
            funding_policy="system",
        )
        await _claim_wakeup_or_fail(wakeup_failed)
        assert not await cancel_scheduled_wakeup(
            wakeup_id=wakeup_failed,
            conversation_id=conversation_id,
            reason="processing rows cannot be cancelled",
        )
        assert await mark_scheduled_wakeup_failed(
            wakeup_id=wakeup_failed,
            error_message="terminal failure",
        )

        # 3) Create -> cancel without claiming
        wakeup_cancelled = f"wake_cancelled_{uuid.uuid4().hex[:8]}"
        await create_scheduled_wakeup(
            wakeup_id=wakeup_cancelled,
            conversation_id=conversation_id,
            tool_call_id="call_cancelled",
            note="cancel me",
            scheduled_seconds=60,
            run_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            max_attempts=3,
            funding_policy="system",
        )
        assert await cancel_scheduled_wakeup(
            wakeup_id=wakeup_cancelled,
            conversation_id=conversation_id,
            reason="cancelled by test",
        )
        cancelled_row = await get_scheduled_wakeup(
            wakeup_id=wakeup_cancelled,
            conversation_id=conversation_id,
        )
        assert cancelled_row is not None
        assert cancelled_row["status"] == SCHEDULED_WAKEUP_STATUS_CANCELLED
        assert cancelled_row["note"] == "cancel me"

        # 4) Listing contract: active-only vs include_terminal
        active_rows = await list_scheduled_wakeups_for_conversation(
            conversation_id=conversation_id,
            include_terminal=False,
            limit=100,
            offset=0,
        )
        active_ids = {row["id"] for row in active_rows}
        assert wakeup_complete not in active_ids
        assert wakeup_failed not in active_ids
        assert wakeup_cancelled not in active_ids

        all_rows = await list_scheduled_wakeups_for_conversation(
            conversation_id=conversation_id,
            include_terminal=True,
            limit=100,
            offset=0,
        )
        by_id = {row["id"]: row for row in all_rows}
        assert by_id[wakeup_complete]["status"] == SCHEDULED_WAKEUP_STATUS_COMPLETED
        assert by_id[wakeup_failed]["status"] == SCHEDULED_WAKEUP_STATUS_FAILED
        assert by_id[wakeup_cancelled]["status"] == SCHEDULED_WAKEUP_STATUS_CANCELLED
    finally:
        await ConversationService.delete_conversation(conversation_id)
