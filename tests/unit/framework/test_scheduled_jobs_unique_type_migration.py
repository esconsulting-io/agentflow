"""Pin the shape of the ``0102_scheduled_jobs_unique_type`` migration.

The unique constraint on ``(tenant_id, job_type)`` cannot be created while a
tenant still has duplicate rows left over from a prior bootstrap race, so the
upgrade must de-duplicate first — keeping the oldest row — and only then add
the constraint.
"""

from __future__ import annotations

import importlib


def test_migration_revision_chain_pinned():
    module = importlib.import_module("migrations.versions.0102_scheduled_jobs_unique_type")
    assert module.revision == "0102_scheduled_jobs_unique_type"
    assert module.down_revision == "0101_execution_metrics_survive_conversation_delete"


def test_migration_upgrade_dedupes_before_constraint():
    module = importlib.reload(importlib.import_module("migrations.versions.0102_scheduled_jobs_unique_type"))

    ops: list[tuple[str, object]] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            ops.append(("execute", str(statement)))

        def create_unique_constraint(self, name: str, table: str, columns: list[str]) -> None:
            ops.append(("create_unique_constraint", (name, table, tuple(columns))))

        def drop_constraint(self, name: str, table: str, type_: str) -> None:
            ops.append(("drop_constraint", (name, table, type_)))

    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        module.upgrade()

        kinds = [kind for kind, _ in ops]
        # Dedupe DELETE must run before the constraint is created.
        assert kinds == ["execute", "create_unique_constraint"]

        dedupe_sql = ops[0][1]
        assert "DELETE FROM scheduled_jobs" in dedupe_sql
        assert "PARTITION BY tenant_id, job_type" in dedupe_sql
        # Keep the oldest row: earliest created_at, tie-broken by id.
        assert "ORDER BY created_at ASC, id ASC" in dedupe_sql
        assert "dup.rn > 1" in dedupe_sql

        _, constraint = ops[1]
        assert constraint == (
            "uq_scheduled_jobs_tenant_id_job_type",
            "scheduled_jobs",
            ("tenant_id", "job_type"),
        )

        ops.clear()
        module.downgrade()
        assert ops == [
            (
                "drop_constraint",
                ("uq_scheduled_jobs_tenant_id_job_type", "scheduled_jobs", "unique"),
            )
        ]
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]
