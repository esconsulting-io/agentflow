#!/usr/bin/env python3
"""Report Alembic schema drift without creating or applying a migration."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from alembic.autogenerate import produce_migrations
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, pool
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core._migration_imports import migration_imports
from agentflow_core.migrations import schema_contract

ROOT = Path(__file__).resolve().parents[1]


def _print_section(title: str, entries: list[str]) -> None:
    print(f"\n{title}")
    for entry in entries:
        print(f"  - {entry}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare the configured PostgreSQL schema to migration metadata without applying migrations."
    )
    parser.add_argument(
        "--validate-contract-only",
        action="store_true",
        help="validate ownership metadata without connecting to PostgreSQL or comparing schema drift",
    )
    args = parser.parse_args()

    metadata = schema_contract.load_target_metadata()
    contract_issues = schema_contract.validate_contract(metadata)
    coverage_gaps = schema_contract.metadata_coverage_gaps(metadata)
    if contract_issues:
        _print_section("Invalid schema ownership contract:", contract_issues)
        return 2

    print(
        f"Schema ownership contract is valid: {len(metadata.tables)} modeled tables, "
        f"{len(schema_contract.EXTERNALLY_OWNED_OBJECTS)} externally owned objects, "
        f"{len(coverage_gaps)} metadata coverage gaps."
    )
    if args.validate_contract_only:
        print("Database drift comparison was not requested.")
        return 0

    config = Config(str(ROOT / "alembic.ini"))
    script_directory = ScriptDirectory.from_config(config)
    with migration_imports():
        expected_heads = tuple(sorted(script_directory.get_heads()))
    engine = create_engine(
        schema_contract.get_database_url(config, require_environment=True),
        poolclass=pool.NullPool,
    )

    try:
        with engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            migration_context = MigrationContext.configure(
                connection, opts=schema_contract.comparison_options(connection)
            )
            current_heads = tuple(sorted(migration_context.get_current_heads()))
            catalog_issues = schema_contract.catalog_contract_issues(connection)
            migration_script = produce_migrations(migration_context, metadata)
    finally:
        engine.dispose()

    revision_issues: list[str] = []
    if current_heads != expected_heads:
        revision_issues.append(
            f"database revision heads {current_heads or ('<none>',)} do not match repository heads {expected_heads}"
        )

    all_diffs = schema_contract.operation_descriptions(migration_script.upgrade_ops_list)
    unsafe_diffs = schema_contract.unsafe_operation_descriptions(migration_script.upgrade_ops_list)
    unexpected_diffs = sorted(set(all_diffs) - set(unsafe_diffs))

    if revision_issues:
        _print_section("Unexpected revision state:", revision_issues)
    if coverage_gaps:
        _print_section("Schema parity coverage gaps:", coverage_gaps)
    if catalog_issues:
        _print_section("Owned-object parity failures:", catalog_issues)
    if unsafe_diffs:
        _print_section("Unsafe destructive diffs:", unsafe_diffs)
    if unexpected_diffs:
        _print_section("Unexpected model/schema diffs:", unexpected_diffs)

    has_failures = bool(revision_issues or coverage_gaps or catalog_issues or all_diffs)
    if has_failures:
        _print_section("Mandatory manual review still required for:", list(schema_contract.MANUAL_REVIEW_CONTRACT))
        print("\nAutogenerate safety check failed; no migration was created or applied.")
        return 1

    print("Alembic autogenerate safety check passed; no schema drift detected and no migration was applied.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, SQLAlchemyError, ValueError) as exc:
        print(f"Alembic autogenerate safety check could not run: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
