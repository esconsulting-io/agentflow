from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

from alembic.operations import ops
from sqlalchemy import MetaData

from migrations import schema_contract
from scripts import check_alembic_autogenerate


class _Connection:
    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def begin(self) -> nullcontext[None]:
        return nullcontext()

    def exec_driver_sql(self, _statement: str) -> None:
        return None


class _Engine:
    def connect(self) -> _Connection:
        return _Connection()

    def dispose(self) -> None:
        return None


def test_retired_memory_blocks_table_is_not_required_by_schema_contract() -> None:
    metadata = schema_contract.load_target_metadata()

    assert "memory_blocks" not in metadata.tables
    assert all(entry.table_name != "memory_blocks" for entry in schema_contract.EXTERNALLY_OWNED_OBJECTS)
    assert "table memory_blocks has no metadata mapping" not in schema_contract.metadata_coverage_gaps(metadata)


def test_drift_gate_fails_for_genuine_metadata_coverage_gap(monkeypatch, capsys) -> None:
    missing_table = schema_contract.ExternallyOwnedObject(
        kind="table",
        table_name="migration_only_events",
        name="migration_only_events",
        owner="migration",
        reason="migration-defined event storage",
    )
    monkeypatch.setattr(schema_contract, "EXTERNALLY_OWNED_OBJECTS", (missing_table,))
    monkeypatch.setattr(schema_contract, "load_target_metadata", MetaData)
    monkeypatch.setattr(schema_contract, "get_database_url", lambda *_args, **_kwargs: "postgresql://unused")
    monkeypatch.setattr(schema_contract, "catalog_contract_issues", lambda _connection: [])
    monkeypatch.setattr(check_alembic_autogenerate, "Config", lambda _path: object())
    monkeypatch.setattr(
        check_alembic_autogenerate,
        "ScriptDirectory",
        SimpleNamespace(from_config=lambda _config: SimpleNamespace(get_heads=lambda: ("head",))),
    )
    monkeypatch.setattr(check_alembic_autogenerate, "create_engine", lambda *_args, **_kwargs: _Engine())
    monkeypatch.setattr(
        check_alembic_autogenerate,
        "MigrationContext",
        SimpleNamespace(configure=lambda *_args, **_kwargs: SimpleNamespace(get_current_heads=lambda: ("head",))),
    )
    monkeypatch.setattr(
        check_alembic_autogenerate,
        "produce_migrations",
        lambda *_args, **_kwargs: SimpleNamespace(upgrade_ops_list=[ops.UpgradeOps([])]),
    )
    monkeypatch.setattr("sys.argv", ["check_alembic_autogenerate.py"])

    assert check_alembic_autogenerate.main() == 1
    assert "table migration_only_events has no metadata mapping" in capsys.readouterr().out
