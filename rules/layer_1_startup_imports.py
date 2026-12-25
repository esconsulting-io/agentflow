"""LAYER-1/startup-imports: core startup loads only the third-party packages its budget lists.

Runs in the ``schema drift`` CI job, not in ``make rules``, because it runs the application's startup.
``scripts/check_startup_imports.py`` registers the bundled agents, loads the configured extensions, imports every
discovered tool module and loads the artifact defaults in a fresh interpreter (the code-definition startup the app,
the workers and every pytest process share), then compares the third-party packages it loaded with
``verification/startup_imports.json``: ``lazy`` packages must never load there, and ``allowed`` only shrinks.

``python scripts/af_rules.py --rule LAYER-1/startup-imports`` runs the check locally.
"""

from __future__ import annotations

from rules.engine.api import External, Rule

RULE = Rule(
    id="LAYER-1/startup-imports",
    title="core startup loads a heavyweight package outside its budget",
    detector=External(
        job="schema drift",
        command="uv run python scripts/check_startup_imports.py",
        baseline="verification/startup_imports.json",
    ),
    mode="external",
    fix=(
        "Import the package where the feature uses it, with a `LAYER-1[optional-sdk]` waiver, or move the code that "
        "needs it out of the modules startup imports (an exception class or data type into a leaf module). "
        "`python scripts/check_startup_imports.py --update` drops allowed packages that left startup."
    ),
    example="agentflow_core/attachments/artifact_export.py",
    rationale=(
        "Every process pays for what startup imports at module scope: the app, each worker and every pytest run "
        "(the mutation gate starts one per suite). A feature's SDK imported eagerly costs seconds per process."
    ),
)
