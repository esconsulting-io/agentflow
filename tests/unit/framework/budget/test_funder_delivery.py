"""Characterization of how one claimed funder outcome is applied to Redis."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest

from agentflow_core.budget import funder_delivery
from agentflow_core.budget.funder_authority import AuthorityUnavailable


def _row(**overrides: Any) -> dict[str, Any]:
    row = {
        "attempt_id": uuid.UUID(int=1),
        "event_id": uuid.UUID(int=2),
        "kind": "settle",
        "previous_digest": None,
        "outcome_digest": "outcome",
        "evidence_digest": "evidence",
        "budget_charge_usd": Decimal("0.25"),
        "sequence": 11,
        "principal_type": "service",
        "user_id": None,
        "run_id": None,
    }
    row.update(overrides)
    return row


def _authority() -> SimpleNamespace:
    return SimpleNamespace(correct=AsyncMock(), settle=AsyncMock(), release=AsyncMock(), redis=object())


@pytest.fixture
def counters(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    user_outcome, run_outcome = AsyncMock(), AsyncMock()
    monkeypatch.setattr(funder_delivery, "UserRedisCounter", lambda _redis: SimpleNamespace(outcome=user_outcome))
    monkeypatch.setattr(funder_delivery, "RunRedisCounter", lambda _redis: SimpleNamespace(outcome=run_outcome))
    monkeypatch.setattr(funder_delivery, "UserCounter", lambda *args: ("user", *args))
    monkeypatch.setattr(funder_delivery, "RunCounter", lambda *args: ("run", *args))
    return {"user": user_outcome, "run": run_outcome}


FENCE = SimpleNamespace(shard="shard", period_start="2026-12-01")


@pytest.mark.parametrize("kind", ["settle", "expire"])
async def test_settlement_and_expiry_settle_the_recorded_charge(kind: str, counters: dict[str, AsyncMock]) -> None:
    authority = _authority()
    row = _row(kind=kind)

    await funder_delivery._apply_outcome_to_redis(authority, FENCE, row)  # type: ignore[arg-type]

    authority.settle.assert_awaited_once_with(FENCE, row["attempt_id"], "evidence", "outcome", Decimal("0.25"))
    authority.correct.assert_not_awaited()
    authority.release.assert_not_awaited()
    counters["user"].assert_not_awaited()
    counters["run"].assert_not_awaited()


async def test_release_without_predecessor_releases(counters: dict[str, AsyncMock]) -> None:
    authority = _authority()
    row = _row(kind="release")

    await funder_delivery._apply_outcome_to_redis(authority, FENCE, row)  # type: ignore[arg-type]

    authority.release.assert_awaited_once_with(FENCE, row["attempt_id"], "evidence", "outcome")
    authority.settle.assert_not_awaited()


async def test_predecessor_digest_applies_a_correction(counters: dict[str, AsyncMock]) -> None:
    authority = _authority()
    row = _row(kind="release", previous_digest="prior")

    await funder_delivery._apply_outcome_to_redis(authority, FENCE, row)  # type: ignore[arg-type]

    authority.correct.assert_awaited_once_with(
        FENCE, row["attempt_id"], row["event_id"], "prior", "outcome", Decimal("0.25")
    )
    authority.release.assert_not_awaited()


async def test_human_and_run_outcomes_update_member_counters(counters: dict[str, AsyncMock]) -> None:
    authority = _authority()
    row = _row(principal_type="human", user_id="user-1", run_id="run-1")

    await funder_delivery._apply_outcome_to_redis(authority, FENCE, row)  # type: ignore[arg-type]

    counters["user"].assert_awaited_once_with(
        ("user", "shard", "2026-12-01", "user-1"), row["attempt_id"], "evidence", 11, Decimal("0.25")
    )
    counters["run"].assert_awaited_once_with(
        ("run", "shard", "run-1"), row["attempt_id"], "evidence", 11, Decimal("0.25")
    )


async def test_human_outcome_without_user_identity_is_refused_after_funder_apply(
    counters: dict[str, AsyncMock],
) -> None:
    authority = _authority()

    with pytest.raises(AuthorityUnavailable, match="lacks a verified user identity"):
        await funder_delivery._apply_outcome_to_redis(
            authority,  # type: ignore[arg-type]
            FENCE,  # type: ignore[arg-type]
            _row(principal_type="human", user_id=None),  # type: ignore[arg-type]
        )

    authority.settle.assert_awaited_once()
    counters["user"].assert_not_awaited()
