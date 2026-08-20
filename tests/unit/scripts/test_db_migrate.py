import asyncio
from pathlib import Path
import subprocess
import sys

import pytest

from framework.extensions.migrations import MigrationPlan, MigrationTarget, extension_migration_schema
from scripts import db_migrate


def test_db_migrate_imports_in_a_fresh_interpreter() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "from scripts import db_migrate"],
        cwd=db_migrate.project_root,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_run_migrations_fails_when_database_url_missing(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AGENTFLOW_ALLOW_NO_DATABASE", raising=False)

    assert db_migrate.run_migrations() is False


def test_run_migrations_can_skip_database_only_when_explicit(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AGENTFLOW_ALLOW_NO_DATABASE", "true")

    assert db_migrate.run_migrations() is True


def test_run_migrations_executes_the_composed_plan(monkeypatch):
    plan = MigrationPlan(
        targets=(
            MigrationTarget(target_id="core", head="core_head"),
            MigrationTarget(
                target_id="customer",
                head="customer_0001",
                versions_root=Path("/extension/versions"),
                version_table_schema=extension_migration_schema("customer"),
            ),
        )
    )
    calls: list[str] = []

    def run_plan(*, database_url: str):
        calls.append(database_url)
        return plan

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db/customer")
    monkeypatch.delenv("SKIP_MIGRATIONS", raising=False)
    monkeypatch.setattr(db_migrate, "run_migration_plan", run_plan)

    assert db_migrate.run_migrations() is True
    assert calls == ["postgresql://user:pass@db/customer"]


def test_migrations_only_mode_blocks_catalog_sync_and_verification(monkeypatch):
    monkeypatch.setattr(db_migrate, "run_migrations", lambda: True)
    monkeypatch.setattr(
        db_migrate,
        "run_code_sync",
        lambda: pytest.fail("catalog sync must not run in migrations-only mode"),
    )
    monkeypatch.setattr(
        db_migrate,
        "verify_database",
        lambda: pytest.fail("verification must not run in migrations-only mode"),
    )

    assert db_migrate.main(migrations_only=True) == 0


def test_main_keeps_async_database_stages_on_one_event_loop(monkeypatch):
    """The cached async engine must remain usable through final verification."""

    stage_loops: dict[str, asyncio.AbstractEventLoop] = {}

    async def backfill_budget_usage() -> bool:
        stage_loops["backfill"] = asyncio.get_running_loop()
        return True

    async def verify_database() -> bool:
        stage_loops["verify"] = asyncio.get_running_loop()
        return True

    async def close_database() -> None:
        stage_loops["close"] = asyncio.get_running_loop()

    monkeypatch.setattr(db_migrate, "run_migrations", lambda: True)
    monkeypatch.setattr(db_migrate, "backfill_budget_usage", backfill_budget_usage)
    monkeypatch.setattr(db_migrate, "run_code_sync", lambda: True)
    monkeypatch.setattr(db_migrate, "verify_database", verify_database)
    monkeypatch.setattr(db_migrate, "close_database", close_database)

    assert db_migrate.main() == 0
    assert stage_loops["backfill"] is stage_loops["verify"] is stage_loops["close"]


def test_run_code_sync_uses_deploy_safe_catalog_command(monkeypatch):
    calls: list[list[str]] = []

    def check_call(command, *, cwd, env):
        calls.append(command)
        assert cwd == str(db_migrate.project_root)
        assert env["TENANT"] == "syncly"

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.delenv("TENANT", raising=False)
    monkeypatch.delenv("SKIP_SEEDING", raising=False)
    monkeypatch.delenv("SKIP_CODE_SYNC", raising=False)
    monkeypatch.setattr(db_migrate.subprocess, "check_call", check_call)

    assert db_migrate.run_code_sync() is True
    assert calls == [[db_migrate.sys.executable, "scripts/sync_system_catalog.py"]]


@pytest.mark.asyncio
async def test_budget_backfill_skips_without_a_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("SKIP_BUDGET_BACKFILL", raising=False)

    assert await db_migrate.backfill_budget_usage() is True


@pytest.mark.asyncio
async def test_budget_backfill_can_be_skipped_explicitly(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db/customer")
    monkeypatch.setenv("SKIP_BUDGET_BACKFILL", "true")

    assert await db_migrate.backfill_budget_usage() is True


@pytest.mark.asyncio
async def test_budget_backfill_never_fails_the_deploy(monkeypatch):
    """A slower activation is recoverable; a release that cannot ship is not."""

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db/customer")
    monkeypatch.delenv("SKIP_BUDGET_BACKFILL", raising=False)

    async def explode():
        raise RuntimeError("database is unreachable")

    monkeypatch.setattr("framework.database.connection.get_database", explode)

    assert await db_migrate.backfill_budget_usage() is True
