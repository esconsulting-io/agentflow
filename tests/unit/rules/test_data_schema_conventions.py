"""DATA-1 to DATA-6 (rules/data_schema_conventions.py): each rule names exactly its offending columns."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from rules import data_schema_conventions as schema
from rules.engine.api import Finding, Script
from rules.engine.repo import Repo


def _metadata() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table("agents", metadata, sa.Column("id", sa.String, primary_key=True))
    sa.Table("conversations", metadata, sa.Column("id", sa.String, primary_key=True))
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
        sa.Column("agent_id", sa.String, info={"fk_exempt": "evidence: summaries outlive the agent"}),
        sa.Column("conversation_id", sa.String, info={"fk_exempt": "summaries outlive the conversation"}),
        sa.Column(
            "is_active", sa.Boolean, info={"lifecycle_exempt": "operational-toggle: switched off and on, not retired"}
        ),
        sa.Column("is_deleted", sa.Boolean, info={"lifecycle_exempt": "no declared case, so still reported"}),
        sa.Column("scope", sa.String, sa.CheckConstraint("scope = ANY (ARRAY['user', 'tenant'])")),
    )
    return metadata


def test_each_rule_names_exactly_the_offending_columns(monkeypatch) -> None:
    repo = Repo()
    monkeypatch.setitem(schema._METADATA, str(repo.root), _metadata())

    found: dict[str, list[str]] = {}
    for rule in schema.RULES:
        assert rule.mode in ("ratchet", "block")  # a DATA rule flips to block once its count reaches 0
        assert isinstance(rule.detector, Script)
        findings = list(rule.detector.run(repo))
        assert all(isinstance(f, Finding) and f.rule == rule.id and not f.path for f in findings)
        found[rule.id] = [finding.key for finding in findings]

    assert found == {
        "DATA-1/closed-vocabulary": ["memories.scope"],
        "DATA-2/naive-timestamp": ["memories.touched_at"],
        "DATA-3/plain-json": ["memories.legacy_payload"],
        "DATA-4/tenant-identity": ["memories.tenant_name"],
        "DATA-5/fk-or-exempt": ["memories.agent_id", "summaries.conversation_id"],
        "DATA-5/lifecycle-flag": ["memories.is_active", "summaries.is_deleted"],
        "DATA-6/float-money": ["memories.cost_usd"],
    }
