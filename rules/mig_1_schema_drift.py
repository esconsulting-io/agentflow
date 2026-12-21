"""MIG-1/schema-drift: the migrated schema equals ``migration_models`` metadata, modulo the ownership contract.

Runs as the CI job ``schema drift``, not in ``make rules``, because it needs a PostgreSQL database: the job migrates
an empty database to head (``alembic upgrade head``) and runs ``scripts/check_alembic_autogenerate.py``, which asks
Alembic's autogenerate what a new revision would contain and fails if it is not empty. Objects owned outside the model
metadata (runtime-provisioned tables, extension lineages) are registered in ``migrations/schema_contract.py``.

``python scripts/af_rules.py --rule MIG-1/schema-drift`` runs the comparison locally against ``DATABASE_URL``, which
must point at a database already migrated to head.
"""

from __future__ import annotations

from rules.engine.api import External, Rule

RULE = Rule(
    id="MIG-1/schema-drift",
    title="migrated schema differs from the model metadata",
    detector=External(
        job="schema drift",
        command="uv run python scripts/check_alembic_autogenerate.py",
        baseline="agentflow_core/migrations/schema_contract.py",
    ),
    mode="external",
    fix=(
        "Add the missing revision with `make db-new-migration` (or change the model to match the migrations), so "
        "autogenerate against a database migrated to head reports nothing."
    ),
    example="agentflow_core/migrations/schema_contract.py",
    rationale=(
        "The model metadata is the schema people read and the tests build. If it drifts from the migrations, "
        "production runs a schema nobody reviewed."
    ),
)
