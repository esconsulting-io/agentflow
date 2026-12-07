"""Schema conventions gate (rulebook DATA-1 to DATA-6): each rule, the shrink-only baseline, and the real schema."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from scripts import check_schema_conventions


def _metadata() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table("agents", metadata, sa.Column("id", sa.String, primary_key=True))
    sa.Table(
        "memories",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        # DATA-1
        sa.Column("status", sa.String, nullable=False),
        sa.Column("scope", sa.String, nullable=False),
        sa.Column("source_kind", sa.String, info={"open_vocabulary": True}),
        sa.Column("mode", sa.Enum("a", "b", name="memory_mode")),
        sa.Column("retry_phase", sa.Integer),
        # DATA-2
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("touched_at", sa.DateTime()),
        # DATA-3
        sa.Column("payload", postgresql.JSONB),
        sa.Column("legacy_payload", sa.JSON),
        # DATA-4
        sa.Column("tenant_name", sa.String),
        # DATA-5
        sa.Column("agent_id", sa.String),
        sa.Column("owner_agent_id", sa.String),
        sa.Column("parent_agent_id", sa.String, sa.ForeignKey("agents.id", ondelete="CASCADE")),
        sa.Column("external_id", sa.String),
        sa.Column("is_active", sa.Boolean),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        # DATA-6
        sa.Column("cost_usd", sa.Float),
        sa.Column("price", sa.Numeric(12, 6)),
        sa.CheckConstraint("status IN ('open', 'closed')", name="ck_memories_status"),
    )
    sa.Table(
        "summaries",
        metadata,
        sa.Column("agent_id", sa.String, info={"fk_exempt": "summaries outlive the agent by design"}),
        sa.Column("scope", sa.String, sa.CheckConstraint("scope = ANY (ARRAY['user', 'tenant'])")),
    )
    return metadata


def test_each_rule_names_exactly_the_offending_columns() -> None:
    found = check_schema_conventions.violations(_metadata())

    assert found == {
        "DATA-1/closed-vocabulary": ["memories.scope"],
        "DATA-2/naive-timestamp": ["memories.touched_at"],
        "DATA-3/plain-json": ["memories.legacy_payload"],
        "DATA-4/tenant-identity": ["memories.tenant_name"],
        "DATA-5/fk-or-exempt": ["memories.agent_id"],
        "DATA-5/lifecycle-flag": ["memories.is_active"],
        "DATA-6/float-money": ["memories.cost_usd"],
    }


def test_baseline_only_shrinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(check_schema_conventions, "BASELINE_PATH", tmp_path / "baseline.json")
    monkeypatch.setattr(check_schema_conventions, "_ROOT", tmp_path)
    metadata = _metadata()
    assert check_schema_conventions.main(["--regenerate"], metadata=metadata) == 0
    assert check_schema_conventions.main([], metadata=metadata) == 0

    # A new column that breaks a rule fails and names the fix.
    metadata.tables["agents"].append_column(sa.Column("deleted_at", sa.DateTime(timezone=True)))
    capsys.readouterr()
    assert check_schema_conventions.main([], metadata=metadata) == 1
    out = capsys.readouterr().out
    assert "[DATA-5/lifecycle-flag] 1 column(s)" in out
    assert "    agents.deleted_at" in out

    # Fixing a baselined column passes, and --update drops it.
    fixed = _metadata()
    fixed.tables["memories"].c.touched_at.type = sa.DateTime(timezone=True)
    assert check_schema_conventions.main([], metadata=fixed) == 0
    assert "1 fixed" in capsys.readouterr().out
    assert check_schema_conventions.main(["--update"], metadata=fixed) == 0
    baseline = json.loads((tmp_path / "baseline.json").read_text())["rules"]
    assert baseline["DATA-2/naive-timestamp"] == []
    assert baseline["DATA-6/float-money"] == ["memories.cost_usd"]


def test_checked_in_baseline_matches_the_schema() -> None:
    current = check_schema_conventions.violations(check_schema_conventions.load_metadata())
    baseline = check_schema_conventions.load_baseline()
    assert set(baseline) == set(check_schema_conventions.RULES)
    for rule, names in current.items():
        assert set(names) <= set(baseline[rule]), f"{rule}: new offenders {sorted(set(names) - set(baseline[rule]))}"
