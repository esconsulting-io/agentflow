"""Build the version query shared by schema readiness and tenant registration."""

from sqlalchemy.dialects.postgresql import dialect

from agentflow_core.database.migration_plan import MigrationPlan

_QUOTE = dialect().identifier_preparer.quote_identifier


def lineage_query(plan: MigrationPlan) -> str:
    # MigrationTarget validates each extension's schema against its deterministic identifier.
    return " UNION ALL ".join(
        f"SELECT {index} AS target_index, version_num FROM "  # noqa: S608  # QRY-5[fixed-identifier]: int index and quoted, validated schema identifiers
        f"{_QUOTE(target.version_table_schema or 'public')}.{_QUOTE('alembic_version')}"
        for index, target in enumerate(plan.targets)
    )
