"""LAYER-1/PLC0415: imports inside functions (ruff PLC0415)."""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

RULE = Rule(
    id="LAYER-1/PLC0415",
    title="import inside a function",
    mode="ratchet",
    detector=Ruff("PLC0415"),
    fix=(
        "Move the import to module top. Type-only use goes under `if TYPE_CHECKING:`. A cycle inside your area is "
        "restructured. A cycle crossing areas, or a deliberate lazy import of a heavy optional dependency, keeps "
        "`# noqa: PLC0415  # LAYER-1: <reason>`."
    ),
    example="framework/agents/identity.py:1",
    rationale="A function-level import hides a dependency (often a cycle) and moves import failures to run time.",
)
