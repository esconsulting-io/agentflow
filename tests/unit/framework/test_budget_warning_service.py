from datetime import datetime, timezone
from unittest.mock import AsyncMock

from agentflow_core.app.conversations import budget_warning_service
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence


def _snapshot(*, tenant: float | None, user: float | None) -> budget_warning_service.BudgetWarningSnapshot:
    return budget_warning_service.BudgetWarningSnapshot(
        period_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        period_resets_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        tenant_remaining_percent=tenant,
        user_remaining_percent=user,
    )


async def test_project_completed_turn_tries_next_scope_when_first_claim_conflicts(monkeypatch) -> None:
    monkeypatch.setattr(
        budget_warning_service,
        "read_snapshot",
        AsyncMock(return_value=_snapshot(tenant=4.0, user=4.0)),
    )
    monkeypatch.setattr(budget_warning_service, "find_assistant_part_id", AsyncMock(return_value="assistant-part"))
    claims: list[str] = []

    async def claim(**kwargs):
        claims.append(kwargs["scope"])
        return None if kwargs["scope"] == "user" else {"scope": "tenant"}

    monkeypatch.setattr(budget_warning_service, "claim_delivery", claim)

    result = await budget_warning_service.project_completed_turn(
        tenant_id="tenant",
        user_id="user",
        conversation_id="conversation",
        root_call_id="root",
        preflight=budget_warning_service.BudgetWarningPreflight(
            funding=AttemptFundingEvidence(
                tenant_id="tenant",
                user_id="user",
                principal_type="human",
                context=None,
                captured_at=datetime.now(timezone.utc),
            ),
            period_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            tenant_remaining_percent=10.0,
            user_remaining_percent=10.0,
        ),
    )

    assert claims == ["user", "tenant"]
    assert result == {"scope": "tenant"}


async def test_project_completed_turn_requires_personal_threshold_entry(monkeypatch) -> None:
    monkeypatch.setattr(
        budget_warning_service,
        "read_snapshot",
        AsyncMock(return_value=_snapshot(tenant=20.0, user=4.0)),
    )
    claim = AsyncMock()
    monkeypatch.setattr(budget_warning_service, "claim_delivery", claim)

    result = await budget_warning_service.project_completed_turn(
        tenant_id="tenant",
        user_id="user",
        conversation_id="conversation",
        root_call_id="root",
        preflight=budget_warning_service.BudgetWarningPreflight(
            funding=AttemptFundingEvidence(
                tenant_id="tenant",
                user_id="user",
                principal_type="human",
                context=None,
                captured_at=datetime.now(timezone.utc),
            ),
            period_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            tenant_remaining_percent=20.0,
            user_remaining_percent=4.0,
        ),
    )

    assert result is None
    claim.assert_not_awaited()


async def test_project_completed_turn_chooses_the_lower_remaining_scope(monkeypatch) -> None:
    monkeypatch.setattr(
        budget_warning_service,
        "read_snapshot",
        AsyncMock(return_value=_snapshot(tenant=2.0, user=4.0)),
    )
    monkeypatch.setattr(budget_warning_service, "find_assistant_part_id", AsyncMock(return_value="assistant-part"))
    claim = AsyncMock(return_value={"scope": "tenant"})
    monkeypatch.setattr(budget_warning_service, "claim_delivery", claim)

    result = await budget_warning_service.project_completed_turn(
        tenant_id="tenant",
        user_id="user",
        conversation_id="conversation",
        root_call_id="root",
        preflight=budget_warning_service.BudgetWarningPreflight(
            funding=AttemptFundingEvidence(
                tenant_id="tenant",
                user_id="user",
                principal_type="human",
                context=None,
                captured_at=datetime.now(timezone.utc),
            ),
            period_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            tenant_remaining_percent=10.0,
            user_remaining_percent=10.0,
        ),
    )

    assert result == {"scope": "tenant"}
    assert claim.await_args.kwargs["scope"] == "tenant"


def test_display_percent_keeps_positive_near_zero_balance_visible() -> None:
    assert budget_warning_service._display_percent(0.04) == 0.1
