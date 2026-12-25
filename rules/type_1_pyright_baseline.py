"""TYPE-1/pyright-baseline: no pyright error, no new pyright warning, and the strict contracts project type-checks.

Runs as the CI job ``typecheck``, not in ``make rules``, because pyright needs the whole environment and minutes.
``scripts/check_pyright_baseline.py`` reads a complete ``pyright --outputjson`` report and fails on any error or on a
warning beyond ``verification/pyright_warning_baseline.json`` (keyed by file, rule and message, with a count; it only
shrinks: ``--write-baseline`` refuses to record a warning the baseline lacks, so once it is empty any warning fails).
The job then runs ``pyright --project pyright-contracts.json``, which allows no error on its hardened paths.

``python scripts/af_rules.py --rule TYPE-1/pyright-baseline`` runs both steps locally.
"""

from __future__ import annotations

from rules.engine.api import External, Rule

_REPORT = '"${TMPDIR:-/tmp}/agentflow-pyright.json"'

RULE = Rule(
    id="TYPE-1/pyright-baseline",
    title="pyright error, new pyright warning, or a broken type contract",
    detector=External(
        job="typecheck",
        command=(
            f"bash -c 'uv run pyright --outputjson > {_REPORT}; "
            f"uv run python scripts/check_pyright_baseline.py {_REPORT} && "
            "uv run pyright --project pyright-contracts.json'"
        ),
        baseline="verification/pyright_warning_baseline.json",
    ),
    mode="external",
    fix=(
        "Fix the diagnostic: annotate, narrow or cast at the boundary. A `type: ignore` names its rule "
        "(`# pyright: ignore[reportX]`). The warning baseline only shrinks; never add to it by hand."
    ),
    example="agentflow_core/attachments/markdown_render.py",
    rationale=(
        "Types are the cheapest contract the code has. New warnings in old files and errors anywhere are how "
        "None-handling and shape bugs reach production."
    ),
)
