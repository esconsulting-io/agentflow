from __future__ import annotations

from contextlib import nullcontext
import os
import subprocess
import sys
from types import SimpleNamespace

from alembic import util
from alembic.operations import ops
from sqlalchemy import Column, Computed, MetaData, Table, Text, text
from sqlalchemy.dialects import postgresql

from agentflow_core.migrations import schema_contract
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


def _generated_column_entry() -> schema_contract.ExternallyOwnedObject:
    return schema_contract.ExternallyOwnedObject(
        kind="column",
        table_name="documents",
        name="content_tsvector",
        owner="migration",
        reason="catalog-owned generated expression",
        expected_generated_expression="to_tsvector('english'::regconfig, content)",
    )


def test_metadata_inspection_does_not_initialize_chat_configuration() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/check_alembic_autogenerate.py", "--validate-contract-only"],
        cwd=check_alembic_autogenerate.ROOT,
        env={**os.environ, "HISTORY_COMPACTION_THRESHOLD_PCT": "invalid-for-runtime"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Schema ownership contract is valid" in result.stdout


def test_retired_memory_blocks_table_is_not_required_by_schema_contract() -> None:
    metadata = schema_contract.load_target_metadata()

    assert "memory_blocks" not in metadata.tables
    assert all(entry.table_name != "memory_blocks" for entry in schema_contract.EXTERNALLY_OWNED_OBJECTS)
    assert "table memory_blocks has no metadata mapping" not in schema_contract.metadata_coverage_gaps(metadata)


def test_computed_columns_use_catalog_comparison_instead_of_alembic_default_hook() -> None:
    metadata = schema_contract.load_target_metadata()
    reflected_table = Table(
        "conversation_parts",
        MetaData(),
        Column(
            "content_tsvector",
            Text,
            Computed("to_tsvector('english', coalesce(content, ''))", persisted=True),
        ),
    )

    assert not schema_contract.include_object(
        metadata.tables["conversation_parts"].c.content_tsvector,
        "content_tsvector",
        "column",
        reflected=False,
        compare_to=reflected_table.c.content_tsvector,
    )


def test_drift_comparison_preserves_sql_like_text_inside_literal_defaults() -> None:
    context = SimpleNamespace(dialect=postgresql.dialect())
    for stored, modeled, changed in (
        ("'current_timestamp'::text", "now()", True),
        ("'key::text'::text", "key", True),
        ("'TRUE'::text", "true", True),
        ("'key::text'::text", "key::text", False),
    ):
        reflected = Column("label", Text(), server_default=text(stored))
        candidate = Column("label", Text(), server_default=modeled)
        operation = ops.AlterColumnOp("example", "label")
        outcome = schema_contract._compare_scalar_default(
            context, operation, None, "example", "label", reflected, candidate
        )
        assert outcome == util.PriorityDispatchResult.STOP
        assert operation.has_changes() == changed, stored


def test_generated_expression_contract_requires_computed_metadata_column(monkeypatch) -> None:
    metadata = MetaData()
    Table("documents", metadata, Column("content_tsvector", Text))
    monkeypatch.setattr(schema_contract, "EXTERNALLY_OWNED_OBJECTS", (_generated_column_entry(),))

    assert schema_contract.validate_contract(metadata) == [
        "generated-expression ownership entry has no computed metadata column: documents.content_tsvector"
    ]


def test_generated_expression_contract_detects_metadata_drift(monkeypatch) -> None:
    metadata = MetaData()
    Table(
        "documents",
        metadata,
        Column(
            "content_tsvector",
            Text,
            Computed("to_tsvector('simple', content)", persisted=True),
        ),
    )
    monkeypatch.setattr(schema_contract, "EXTERNALLY_OWNED_OBJECTS", (_generated_column_entry(),))

    assert schema_contract.validate_contract(metadata) == [
        "unexpected metadata generated expression for documents.content_tsvector: "
        "expected to_tsvector('english'::regconfig, content), found to_tsvector('simple', content)"
    ]


def test_catalog_contract_reports_generated_expression_drift(monkeypatch) -> None:
    catalog_row = SimpleNamespace(
        kind="column",
        table_name="documents",
        object_name="content_tsvector",
        formatted_type="tsvector",
        generated_expression="to_tsvector('simple'::regconfig, content)",
    )
    connection = SimpleNamespace(execute=lambda *_args, **_kwargs: [catalog_row])
    monkeypatch.setattr(schema_contract, "EXTERNALLY_OWNED_OBJECTS", (_generated_column_entry(),))

    assert schema_contract.catalog_contract_issues(connection) == [
        "unexpected generated expression for migration-owned column documents.content_tsvector: "
        "expected to_tsvector('english'::regconfig, content), found to_tsvector('simple'::regconfig, content)"
    ]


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


def test_dropped_lifecycle_columns_stay_unmapped_and_unexpected_reappearance_is_visible() -> None:
    metadata = schema_contract.load_target_metadata()
    retired = [entry for entry in schema_contract.EXTERNALLY_OWNED_OBJECTS if entry.owner == "retired"]

    dropped = {
        ("agent_artifacts", "is_active"),
        ("agent_guardrails", "is_active"),
        ("agent_knowledge_bases", "is_active"),
        ("agent_mcp_servers", "is_active"),
        ("agent_skills", "is_active"),
        ("agent_subagents", "is_active"),
        ("agent_tools", "is_active"),
        ("agents", "is_active"),
        ("artifacts", "is_active"),
        ("conversations", "is_active"),
        ("guardrails", "is_active"),
        ("knowledge_bases", "is_active"),
        ("mention_types", "is_active"),
        ("prompt_blocks", "is_active"),
        ("skills", "is_active"),
        ("slack_user_links", "is_active"),
        ("llm_configurations", "is_active"),
        ("llm_configurations", "deleted_at"),
        ("custom_api_integrations", "is_active"),
        ("custom_api_integrations", "deleted_at"),
        ("slack_installations", "is_enabled"),
        ("slack_installations", "disabled_at"),
    }
    assert not dropped.intersection((entry.table_name, entry.name) for entry in retired)
    assert schema_contract.validate_contract(metadata) == []
    assert schema_contract.metadata_coverage_gaps(metadata) == []
    for table, name in dropped:
        assert name not in metadata.tables[table].c
        reflected = Table(table, MetaData(), Column(name, Text))
        assert schema_contract.include_object(reflected.c[name], name, "column", reflected=True, compare_to=None)


def test_a_retired_column_that_is_mapped_again_fails_the_contract(monkeypatch) -> None:
    metadata = MetaData()
    Table("llm_configurations", metadata, Column("is_active", Text))
    entry = schema_contract.ExternallyOwnedObject(
        "column", "llm_configurations", "is_active", "retired", "awaiting its drop", "boolean"
    )
    monkeypatch.setattr(schema_contract, "EXTERNALLY_OWNED_OBJECTS", (entry,))

    assert schema_contract.validate_contract(metadata) == [
        "retired column is mapped again; remove its ownership entry: llm_configurations.is_active"
    ]
