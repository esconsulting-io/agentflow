"""LAYER-1/PLC0415: imports inside functions (ruff PLC0415)."""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

RULE = Rule(
    id="LAYER-1/PLC0415",
    title="import inside a function",
    mode="block",
    detector=Ruff("PLC0415"),
    waiver_cases={
        "optional-sdk": "a feature loads its optional or heavyweight SDK only when used",
        "provider-runtime": "native providers and extension discovery must work without the fallback LLM runtime",
        "public-export": "package exports must not start the execution or database runtime",
        "registration": "an explicitly selected extension or discovery step owns registration side effects",
        "bundled-content": "an installation can omit the bundled tools or migration history",
        "parser-worker": "the parser process must apply resource limits first and load only the selected reader",
        "worker-dispatch": "post-commit cancellation dispatch optionally starts the full agent worker in this process",
        "optional-telemetry": "reporting dropped log batches must not initialize request context at startup",
    },
    fix=(
        "Move imports to module scope and put type-only dependencies under TYPE_CHECKING. "
        "Break cycles by moving shared definitions into a lower module. For intentional lazy loading, "
        "name an allowed case and explain why the dependency must stay deferred at this site."
    ),
    example="agentflow_core/config/agent_identity.py:1",
    rationale="A function-level import hides a dependency (often a cycle) and moves import failures to run time.",
)
