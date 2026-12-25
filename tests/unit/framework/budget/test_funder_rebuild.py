"""Characterization of funder rebuild progress, page staging and authority preconditions."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
import uuid

import pytest

from agentflow_core.budget import funder_rebuild
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.utils.usd import usd_units


def _fence(**overrides: Any) -> SimpleNamespace:
    values = {
        "generation": uuid.UUID(int=1),
        "policy_digest": "p" * 64,
        "cap_usd": Decimal("10"),
        "shard": SimpleNamespace(environment="test", tenant_shard_key="shard-1"),
        "attempt_key": lambda attempt_id: f"attempt:{attempt_id}",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _authority_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "leased": False,
        "opening_changed": False,
        "epoch": 0,
        "generation": uuid.UUID(int=1),
        "policy_digest": "p" * 64,
        "cap_usd": Decimal("10"),
        "environment": "test",
        "shard_key": "shard-1",
    }
    row.update(overrides)
    return row


def test_replay_start_without_checkpoint_begins_at_opening_balance() -> None:
    start = funder_rebuild._replay_start(None, {"opening_settled_usd": Decimal("3")}, "opening")

    assert start == (0, "opening", Decimal("3"), Decimal(0), 0)


def test_replay_start_resumes_saved_progress() -> None:
    checkpoint = {
        "checkpoint_cursor": 7,
        "checkpoint_checksum": "saved",
        "checkpoint_settled": Decimal("4"),
        "checkpoint_reserved": Decimal("1"),
        "checkpoint_active": 2,
        "opening_settled_usd": Decimal("3"),
    }

    assert funder_rebuild._replay_start(checkpoint, checkpoint, "opening") == (
        7,
        "saved",
        Decimal("4"),
        Decimal("1"),
        2,
    )


def test_replay_start_resumed_before_first_page_uses_opening_totals() -> None:
    checkpoint = {
        "checkpoint_cursor": 0,
        "checkpoint_checksum": None,
        "checkpoint_settled": Decimal("9"),
        "checkpoint_reserved": Decimal("9"),
        "checkpoint_active": 9,
        "opening_settled_usd": Decimal("3"),
    }

    assert funder_rebuild._replay_start(checkpoint, checkpoint, "opening") == (
        0,
        "opening",
        Decimal("3"),
        Decimal(0),
        0,
    )


def test_rebuildable_authority_accepts_matching_unleased_row() -> None:
    funder_rebuild._require_rebuildable_authority(_authority_row(), _fence(), initial=True)


def test_rebuildable_authority_allows_held_lease_after_opening_change() -> None:
    funder_rebuild._require_rebuildable_authority(
        _authority_row(leased=True, opening_changed=True), _fence(), initial=False
    )


@pytest.mark.parametrize(
    ("overrides", "initial", "message"),
    [
        ({"leased": True}, False, "lease is already held"),
        ({"epoch": 1}, True, "cannot reuse an existing generation"),
        ({"generation": uuid.UUID(int=2)}, True, "cannot reuse an existing generation"),
        ({"policy_digest": "q" * 64}, False, "silently change captured policy"),
        ({"cap_usd": Decimal("11")}, False, "silently change captured policy"),
        ({"environment": "prod"}, False, "shard identity differs"),
        ({"shard_key": "shard-2"}, False, "shard identity differs"),
    ],
)
def test_rebuildable_authority_refusals(overrides: dict[str, Any], initial: bool, message: str) -> None:
    with pytest.raises(AuthorityUnavailable, match=message):
        funder_rebuild._require_rebuildable_authority(_authority_row(**overrides), _fence(), initial=initial)


async def test_stage_replay_page_folds_totals_and_stages_page() -> None:
    script = AsyncMock(return_value=b"applied")
    redis = Mock(register_script=Mock(return_value=script))
    authority = SimpleNamespace(redis=redis)
    rows = [
        {
            "attempt_id": "a",
            "enrollment_order": 4,
            "evidence_digest": "evidence-a",
            "ceiling_usd": Decimal("0.50"),
            "kind": None,
            "previous_digest": None,
            "outcome_digest": None,
            "budget_charge_usd": None,
            "terminal_digest": None,
            "terminal_charge": None,
        },
        {
            "attempt_id": "b",
            "enrollment_order": 9,
            "evidence_digest": "evidence-b",
            "ceiling_usd": Decimal("0.50"),
            "kind": "settle",
            "previous_digest": None,
            "outcome_digest": "outcome-b",
            "budget_charge_usd": Decimal("0.20"),
            "terminal_digest": "outcome-b",
            "terminal_charge": Decimal("0.20"),
        },
    ]
    token = uuid.UUID(int=5)

    cursor, checksum, totals = await funder_rebuild._stage_replay_page(
        authority,  # type: ignore[arg-type]
        _fence(),  # type: ignore[arg-type]
        rows,  # type: ignore[arg-type]
        keys=("guard", "stage"),
        token=token,
        cursor=2,
        checksum="prior",
        totals=(Decimal("1"), Decimal("0"), 0),
    )

    payload, _, _, _ = funder_rebuild._replay_page(rows)  # type: ignore[arg-type]
    encoded = funder_rebuild.json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert cursor == 9
    assert checksum == funder_rebuild.hashlib.sha256(("prior" + encoded).encode()).hexdigest()
    assert totals == (Decimal("1.20"), Decimal("0.50"), 1)
    redis.register_script.assert_called_once_with(funder_rebuild._PAGE)
    script.assert_awaited_once_with(
        keys=["guard", "stage", "attempt:a", "attempt:b"], args=[str(token), 2, 9, checksum, encoded]
    )


async def test_require_stage_matches_accepts_durable_totals() -> None:
    hmget = AsyncMock(return_value=[str(usd_units(Decimal("1.2"))).encode(), "0", b"1", "sum"])
    authority = SimpleNamespace(redis=SimpleNamespace(hmget=hmget))

    await funder_rebuild._require_stage_matches(
        authority,  # type: ignore[arg-type]
        "stage",
        checksum="sum",
        totals=(Decimal("1.2"), Decimal("0"), 1),
    )

    hmget.assert_awaited_once_with("stage", "settled", "reserved", "active", "checksum")


async def test_require_stage_matches_refuses_divergent_stage() -> None:
    authority = SimpleNamespace(redis=SimpleNamespace(hmget=AsyncMock(return_value=["0", "0", "0", "other"])))

    with pytest.raises(AuthorityUnavailable, match="does not match the durable cutoff"):
        await funder_rebuild._require_stage_matches(
            authority,  # type: ignore[arg-type]
            "stage",
            checksum="sum",
            totals=(Decimal("0"), Decimal("0"), 0),
        )
