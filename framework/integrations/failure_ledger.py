"""Member-scoped failure evidence; authentication never increments outage counters."""

from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

IntegrationFailureReason = Literal["transport", "protocol", "missing_capabilities", "needs_reauth", "not_connected"]


async def record_integration_failure(
    session: AsyncSession,
    *,
    user_id: str,
    entry_id: str,
    reason: IntegrationFailureReason,
    missing_capabilities: Sequence[str] = (),
    agent_id: str,
    conversation_id: str | None = None,
) -> None:
    if reason not in {"transport", "protocol", "missing_capabilities", "needs_reauth", "not_connected"}:
        raise ValueError("Unknown integration failure reason")
    await session.execute(
        sa.text("""
        INSERT INTO integration_failure_ledger
            (user_id, entry_id, reason, missing_capabilities, consecutive_failures,
             window_started_at, last_failure_at, agent_id, conversation_id)
        VALUES (:user_id, :entry_id, :reason, CAST(:missing AS jsonb), :count, now(), now(),
                :agent_id, :conversation_id)
        ON CONFLICT (user_id, agent_id, entry_id) DO UPDATE SET
            reason = EXCLUDED.reason, missing_capabilities = EXCLUDED.missing_capabilities,
            consecutive_failures = CASE
                WHEN EXCLUDED.consecutive_failures = 0 THEN 0
                WHEN integration_failure_ledger.reason IN ('transport', 'protocol')
                     AND integration_failure_ledger.window_started_at > now() - interval '5 minutes'
                    THEN integration_failure_ledger.consecutive_failures + 1
                ELSE 1 END,
            window_started_at = CASE
                WHEN integration_failure_ledger.reason IN ('transport', 'protocol')
                     AND integration_failure_ledger.window_started_at > now() - interval '5 minutes'
                    THEN integration_failure_ledger.window_started_at ELSE now() END,
            last_failure_at = now(),
            conversation_id = COALESCE(EXCLUDED.conversation_id, integration_failure_ledger.conversation_id)
        WHERE NOT (
            integration_failure_ledger.reason IN ('needs_reauth', 'missing_capabilities')
            AND EXCLUDED.reason IN ('transport', 'protocol')
        )
    """),
        {
            "user_id": user_id,
            "entry_id": entry_id,
            "reason": reason,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "missing": json.dumps(list(missing_capabilities)),
            "count": 1 if reason in {"transport", "protocol"} else 0,
        },
    )


async def record_integration_success(
    session: AsyncSession,
    *,
    user_id: str,
    entry_id: str,
    agent_id: str | None = None,
    auth_succeeded: bool = False,
    granted_capabilities: Sequence[str] = (),
) -> None:
    if not auth_succeeded and agent_id is None:
        raise ValueError("A successful tool call must identify its agent")
    await session.execute(
        sa.text("""
        DELETE FROM integration_failure_ledger
        WHERE user_id = :user_id AND entry_id = :entry_id AND (
            (:auth_succeeded AND (reason IN ('needs_reauth', 'not_connected')
                OR (reason = 'missing_capabilities' AND missing_capabilities <@ CAST(:granted AS jsonb))))
            OR (agent_id = :agent_id AND reason IN ('transport', 'protocol', 'not_connected'))
        )
        """),
        {
            "user_id": user_id,
            "entry_id": entry_id,
            "agent_id": agent_id,
            "auth_succeeded": auth_succeeded,
            "granted": json.dumps(list(granted_capabilities)),
        },
    )
