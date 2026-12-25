"""ORG-1/C901: functions over cyclomatic complexity 25 (ruff C901)."""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

MAX_COMPLEXITY = 25

RULE = Rule(
    id="ORG-1/C901",
    title=f"function cyclomatic complexity over {MAX_COMPLEXITY}",
    mode="block",
    detector=Ruff("C901", config=(f"lint.mccabe.max-complexity={MAX_COMPLEXITY}",)),
    fix=(
        f"Split the function into named helpers (one decision per helper) until complexity is at most "
        f"{MAX_COMPLEXITY}. Behaviour-preserving; add a characterization test first if none covers it."
    ),
    example="agentflow_core/tenant_discovery.py:130",
)
