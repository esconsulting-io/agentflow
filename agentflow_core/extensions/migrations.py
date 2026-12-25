"""Core-owned planning and execution for independent extension migrations."""

from __future__ import annotations

from alembic import command

from agentflow_core.database.migration_plan import (
    ExtensionMigrationError,
    MigrationPlan,
    MigrationTarget,
    PendingRevision,
    alembic_config_for_target,
    build_migration_plan,
    extension_migration_schema,
    pending_revisions,
    revision_backward_compatible,
    revision_compatible_after,
)


def run_migration_plan(
    *,
    database_url: str,
    module_names: tuple[str, ...] | list[str] | None = None,
) -> MigrationPlan:
    """Upgrade core, then each configured extension in deterministic id order."""
    if not isinstance(database_url, str) or not database_url.strip():
        raise ValueError("database_url must be a non-empty string")
    plan = build_migration_plan(module_names)
    for target in plan.targets:
        command.upgrade(alembic_config_for_target(target, database_url=database_url), "head")
    return plan


__all__ = [
    "ExtensionMigrationError",
    "MigrationPlan",
    "MigrationTarget",
    "PendingRevision",
    "alembic_config_for_target",
    "build_migration_plan",
    "extension_migration_schema",
    "pending_revisions",
    "revision_backward_compatible",
    "revision_compatible_after",
    "run_migration_plan",
]
