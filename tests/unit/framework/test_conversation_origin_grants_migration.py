"""Pin the access-sensitive shape of the conversation origin/grants migration."""

from __future__ import annotations

import importlib
from typing import Any


def test_migration_revision_chain_pinned() -> None:
    module = importlib.import_module("migrations.versions.0071_conversation_origin_grants_refs")
    assert module.revision == "0071_conversation_origin_grants_refs"
    assert module.down_revision == "0070_tenant_agent_display_names"


def test_migration_backfills_trigger_actor_grants_before_metadata_cleanup() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0071_conversation_origin_grants_refs"))
    raw_sql: list[str] = []
    bind_names: set[str] = set()

    class _FakeOp:
        def execute(self, statement: object) -> None:
            raw_sql.append(str(statement))
            bind_names.update(getattr(statement, "_bindparams", {}).keys())

        def create_index(self, name: str, *_args: Any, **_kwargs: Any) -> None:
            raw_sql.append(f"CREATE INDEX {name}")

        def __getattr__(self, _name: str) -> Any:
            def _noop(*_args: Any, **_kwargs: Any) -> None:
                return None

            return _noop

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    upgrade_sql = "\n".join(raw_sql)
    trigger_grant_index = upgrade_sql.index("'workflow_trigger'")
    metadata_cleanup_index = upgrade_sql.index("- 'triggered_by_user_id'")
    origin_normalization_index = upgrade_sql.index("SET origin_type = CASE")
    dedupe_index = upgrade_sql.index("'pre_normalized_origin_id'")
    owner_origin_index = upgrade_sql.index("CREATE INDEX ix_conversations_owner_origin_origin_id")
    context_ref_insert_index = upgrade_sql.index("INSERT INTO conversation_context_refs")
    workflow_metadata_cleanup_index = upgrade_sql.index("- 'journey_uuid'")

    assert trigger_grant_index < metadata_cleanup_index
    assert origin_normalization_index < dedupe_index < owner_origin_index
    assert context_ref_insert_index < workflow_metadata_cleanup_index
    assert workflow_metadata_cleanup_index < metadata_cleanup_index
    assert "NULLIF(trim(extra_metadata->>'triggered_by_user_id'), '') AS triggered_user_id" in upgrade_sql
    assert "PARTITION BY owner_user_id, origin_type, origin_id" in upgrade_sql
    assert "origin_id = NULL" in upgrade_sql
    assert "triggered_user_id IS DISTINCT FROM owner_user_id" in upgrade_sql
    assert "extra_metadata->>'object_type'" in upgrade_sql
    assert "extra_metadata->>'object_id'" in upgrade_sql
    assert "extra_metadata->>'playbookUuid'" in upgrade_sql
    assert "extra_metadata->'source_ref'->>'playbookUuid'" in upgrade_sql
    assert "origin_metadata->>'instance_uuid'" in upgrade_sql
    assert "extra_metadata->>'instance_uuid'" in upgrade_sql
    assert "origin_id" in upgrade_sql
    assert "origin_metadata->>'pre_normalized_origin_id'" in upgrade_sql
    assert "'journey_instance'" in upgrade_sql
    assert "'workflow_instance'" in upgrade_sql
    assert "'account'" in upgrade_sql
    assert "primary_type IS DISTINCT FROM 'account'" in upgrade_sql
    assert "FROM conversation_markers" in upgrade_sql
    assert "kind = 'read_cursor'" in upgrade_sql
    assert "ON CONFLICT (conversation_id, user_id) DO UPDATE" in upgrade_sql
    assert upgrade_sql.index("kind = 'read_cursor'") < upgrade_sql.index("DELETE FROM conversation_markers")
    assert "::timestamptz" not in upgrade_sql
    assert "|| ':' || 'primary'" in upgrade_sql
    assert "- 'record_type'" in upgrade_sql
    assert "- 'record_id'" in upgrade_sql
    assert "- 'object_type'" in upgrade_sql
    assert "- 'object_id'" in upgrade_sql
    assert "- 'primary_object_kind'" in upgrade_sql
    assert "- 'primary_object_id'" in upgrade_sql
    assert "'syncly_journey'" not in upgrade_sql
    assert "'journey_node'" not in upgrade_sql
    assert "%(primary)s" not in upgrade_sql
    assert not bind_names
    for unsafe_literal in ("':owner:'", "':workflow_trigger:'", "':read:'", "':syncly:'", "':primary'"):
        assert unsafe_literal not in upgrade_sql
