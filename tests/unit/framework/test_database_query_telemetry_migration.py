from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest


def _migration():
    return importlib.reload(importlib.import_module("migrations.versions.0148_database_query_telemetry"))


def test_query_telemetry_migration_extends_normalization_head() -> None:
    migration = _migration()

    assert migration.revision == "0148_database_query_telemetry"
    assert migration.down_revision == "0147_normalize_tenant_schema_signatures"


def test_query_telemetry_migration_installs_extension_in_public(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    statements: list[str] = []
    monkeypatch.setattr(
        migration,
        "op",
        SimpleNamespace(execute=lambda statement: statements.append(str(statement))),
    )

    migration.upgrade()

    assert statements == ["CREATE EXTENSION IF NOT EXISTS pg_stat_statements WITH SCHEMA public"]


def test_query_telemetry_downgrade_preserves_operator_state(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setattr(
        migration,
        "op",
        SimpleNamespace(execute=lambda _statement: pytest.fail("downgrade must not drop the extension")),
    )

    migration.downgrade()
