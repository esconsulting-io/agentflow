"""Characterization of one funder rebuild replay page: attempt phases, payload and totals."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from framework.budget.funder_authority import usd_units
from framework.budget.funder_rebuild import _replay_page


def _row(attempt: str, order: int, kind: str | None, **overrides: Any) -> dict[str, Any]:
    row = {
        "attempt_id": attempt,
        "enrollment_order": order,
        "evidence_digest": f"evidence-{attempt}",
        "ceiling_usd": Decimal("0.50"),
        "kind": kind,
        "previous_digest": None,
        "outcome_digest": None if kind is None else f"outcome-{attempt}",
        "budget_charge_usd": Decimal("0.20"),
        "terminal_digest": None,
        "terminal_charge": None,
    }
    row.update(overrides)
    return row


def test_replay_page_classifies_reserved_settled_and_corrective_release() -> None:
    rows = [
        _row("a", 1, None),
        _row("b", 2, "settle", terminal_digest="t-b", terminal_charge=Decimal("0.20")),
        _row("c", 3, "release", previous_digest=None, budget_charge_usd=Decimal("0")),
        _row("d", 4, "release", previous_digest="prior", budget_charge_usd=Decimal("0.05")),
    ]

    payload, settled, reserved, active = _replay_page(rows)

    assert [entry["phase"] for entry in payload] == ["reserved", "settled", "released", "settled"]
    assert reserved == Decimal("0.50")
    assert active == 1
    assert settled == Decimal("0.25")
    assert payload[0] == {
        "attempt_id": "a",
        "enrollment_order": 1,
        "evidence": "evidence-a",
        "ceiling": str(usd_units(Decimal("0.50"))),
        "phase": "reserved",
        "charge": str(usd_units(Decimal(0))),
        "outcome": None,
        "terminal_outcome": None,
        "terminal_charge": str(usd_units(Decimal(0))),
    }
    assert payload[1]["terminal_outcome"] == "t-b"
    assert payload[1]["terminal_charge"] == str(usd_units(Decimal("0.20")))


def test_empty_page_has_zero_totals() -> None:
    assert _replay_page([]) == ([], Decimal(0), Decimal(0), 0)
