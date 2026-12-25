"""LAYER-1/cold-imports: every production module imports alone in a fresh interpreter; no new import cycle.

Runs as its own CI job (``cold imports 1/4`` .. ``cold imports 4/4``), not in ``make rules``, because it imports the
application. ``scripts/check_cold_imports.py`` has a static part and a dynamic part:

- static (also a ``lint`` step and a pre-commit hook, ``--static-only``): the import-time import graph may not gain a
  module in a cycle (``verification/import_cycles.json`` only shrinks), and the layer
  contract "agentflow_core/app load no
  bundled content" holds transitively at import time;
- dynamic: each production module is imported alone, with no first-party module preloaded, so every entry order into
  every cycle is tried.

``python scripts/af_rules.py --rule LAYER-1/cold-imports`` runs the whole check locally (all shards in one process).
"""

from __future__ import annotations

from rules.engine.api import External, Rule

RULE = Rule(
    id="LAYER-1/cold-imports",
    title="module fails to import cold, or joins an import cycle",
    detector=External(
        job="cold imports 1/4..4/4",
        command="uv run python scripts/check_cold_imports.py",
        baseline="verification/import_cycles.json",
    ),
    mode="external",
    fix=(
        "Break the cycle: move the shared name to a leaf module, or import the module rather than the name. For a "
        "broken layer contract, import the content lazily where it is used or register it through an extension. "
        "`python scripts/check_cold_imports.py --update` drops modules that left a cycle."
    ),
    example="agentflow_core/config/agent_identity.py",
    rationale=(
        "Two PRs can each pass CI and break main together by closing an import cycle: `from a import name` fails when "
        "`a` is only partly initialised, depending on which module of the cycle is imported first."
    ),
)
