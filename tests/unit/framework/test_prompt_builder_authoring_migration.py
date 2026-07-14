"""Pin the schema hard cut and fail-safe downgrade for Prompt Builder authoring."""

from __future__ import annotations

import importlib

import pytest
from sqlalchemy.dialects import postgresql

pytestmark = pytest.mark.unit


class _FakeBind:
    def __init__(self, rows: list[tuple[object, ...]] | None = None) -> None:
        self.rows = rows or []
        self.statements: list[str] = []

    def execute(self, statement: object) -> _FakeBind:
        self.statements.append(str(statement))
        return self

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.bind = _FakeBind()

    def get_bind(self) -> _FakeBind:
        return self.bind

    def add_column(self, table: str, column: object) -> None:
        self.calls.append(("add_column", table, column.name, column.type))  # type: ignore[attr-defined]

    def drop_column(self, table: str, name: str) -> None:
        self.calls.append(("drop_column", table, name))

    def execute(self, statement: object) -> None:
        self.calls.append(("execute", str(statement)))

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.calls.append(("create_check_constraint", name, table, condition))

    def drop_constraint(self, name: str, table: str, *, type_: str) -> None:
        self.calls.append(("drop_constraint", name, table, type_))

    def create_foreign_key(
        self,
        name: str,
        source: str,
        referent: str,
        local_cols: list[str],
        remote_cols: list[str],
        *,
        ondelete: str,
    ) -> None:
        self.calls.append(
            ("create_foreign_key", name, source, referent, tuple(local_cols), tuple(remote_cols), ondelete)
        )

    def create_index(
        self,
        name: str,
        table: str,
        columns: list[str],
        *,
        unique: bool = False,
        postgresql_where: object | None = None,
    ) -> None:
        self.calls.append(("create_index", name, table, tuple(columns), unique, str(postgresql_where)))

    def drop_index(self, name: str, *, table_name: str) -> None:
        self.calls.append(("drop_index", name, table_name))


def _run(direction: str) -> tuple[object, list[tuple[object, ...]]]:
    module = importlib.reload(importlib.import_module("migrations.versions.0131_prompt_builder_authoring"))
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]
    try:
        getattr(module, direction)()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]
    return module, fake_op.calls


def test_prompt_builder_authoring_migration_is_single_head_successor() -> None:
    module = importlib.import_module("migrations.versions.0131_prompt_builder_authoring")

    assert module.revision == "0131_prompt_builder_authoring"
    assert module.down_revision == "0130_canonical_tool_source"
    assert module.branch_labels is None
    assert module.depends_on is None


def test_upgrade_hard_cuts_prompt_config_to_one_ordered_jsonb_list() -> None:
    _module, calls = _run("upgrade")

    added = [call for call in calls if call[0] == "add_column"]
    block_ids = next(call for call in added if call[1:3] == ("prompt_configs", "block_ids"))
    assert isinstance(block_ids[3], postgresql.JSONB)

    sql = "\n".join(call[1] for call in calls if call[0] == "execute")
    assert "COALESCE(static_block_ids, '[]'::jsonb) || COALESCE(dynamic_block_ids, '[]'::jsonb)" in sql
    # The backfill dedupes names that appear in both legacy lists, keeping
    # first-occurrence order — duplicate ids would fail composition
    # validation on every read forever.
    assert "MIN(ord) AS first_ord" in sql
    assert "GROUP BY value" in sql
    assert "jsonb_agg(value ORDER BY first_ord)" in sql
    assert "DELETE FROM prompt_configs" not in sql

    copy_index = next(index for index, call in enumerate(calls) if call[0] == "execute" and "SET block_ids" in call[1])
    drop_dynamic_index = calls.index(("drop_column", "prompt_configs", "dynamic_block_ids"))
    drop_static_index = calls.index(("drop_column", "prompt_configs", "static_block_ids"))
    assert copy_index < drop_dynamic_index < drop_static_index

    assert (
        "create_check_constraint",
        "ck_agents_prompt_authority",
        "agents",
        "prompt_authority IN ('legacy', 'blocks')",
    ) in calls
    assert any(
        call[:4] == ("create_foreign_key", "fk_prompt_blocks_owner_agent_id_agents", "prompt_blocks", "agents")
        for call in calls
    )
    assert any(call[:3] == ("create_index", "uq_prompt_blocks_active_owner_name", "prompt_blocks") for call in calls)


def test_upgrade_validates_existing_dynamic_bodies_before_schema_changes() -> None:
    module = importlib.import_module("migrations.versions.0131_prompt_builder_authoring")

    valid_bind = _FakeBind(rows=[("id-1", "greeting", "Hello {{ user_name }}")])
    module._validate_dynamic_prompt_block_bodies(valid_bind)
    assert "block_type = 'dynamic'" in valid_bind.statements[0]

    invalid_bind = _FakeBind(
        rows=[
            ("id-1", "greeting", "Hello {{ user_name }}"),
            ("id-2", "broken", "{{ not_a_known_variable }}"),
            ("id-3", "loops", "{% for x in y %}{{ x }}{% endfor %}"),
        ]
    )
    with pytest.raises(RuntimeError) as exc_info:
        module._validate_dynamic_prompt_block_bodies(invalid_bind)
    message = str(exc_info.value)
    assert "broken (id=id-2)" in message
    assert "loops (id=id-3)" in message
    assert "greeting" not in message


def test_downgrade_refuses_lossy_agent_shadows_and_ordered_config_splitting() -> None:
    _module, calls = _run("downgrade")

    sql = "\n".join(call[1] for call in calls if call[0] == "execute")
    assert "Cannot downgrade while active agent-owned prompt blocks exist" in sql
    assert "Cannot downgrade populated ordered prompt configs" in sql
    assert "DELETE FROM prompt_blocks" not in sql
    assert "DELETE FROM prompt_configs" not in sql

    add_static = next(
        index for index, call in enumerate(calls) if call[:3] == ("add_column", "prompt_configs", "static_block_ids")
    )
    add_dynamic = next(
        index for index, call in enumerate(calls) if call[:3] == ("add_column", "prompt_configs", "dynamic_block_ids")
    )
    lossy_guard = next(
        index for index, call in enumerate(calls) if call[0] == "execute" and "populated ordered" in call[1]
    )
    drop_ordered = calls.index(("drop_column", "prompt_configs", "block_ids"))
    assert add_static < add_dynamic < lossy_guard < drop_ordered
