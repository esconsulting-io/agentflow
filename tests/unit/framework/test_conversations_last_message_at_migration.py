"""Pin the shape of the ``0066_conversations_last_message_at`` migration.

The backfill UPDATE is the only nontrivial step: each row has to land on
``MAX(started_at)`` across its user-visible parts (or ``created_at`` if
the conversation has none), so the SPA's unread comparison degrades
gracefully on chats that pre-date the column without lighting up the dot
for chats whose only post-read activity was background tool/system churn.
"""

from __future__ import annotations

import importlib


def test_migration_revision_chain_pinned():
    module = importlib.import_module("migrations.versions.0066_conversations_last_message_at")
    assert module.revision == "0066_conversations_last_message_at"
    assert module.down_revision == "0065_conversation_source_dedup_index"


def test_migration_upgrade_adds_column_and_backfills():
    """Verify the migration adds the column and issues a visible-part MAX
    backfill that mirrors the runtime ``is_user_visible_part`` rules.
    """
    module = importlib.reload(importlib.import_module("migrations.versions.0066_conversations_last_message_at"))

    added_columns: list[tuple[str, object]] = []
    dropped_columns: list[tuple[str, str]] = []
    raw_sql: list[str] = []

    class _FakeOp:
        def add_column(self, table: str, column: object) -> None:
            added_columns.append((table, column))

        def execute(self, statement: object) -> None:
            raw_sql.append(str(statement))

        def drop_column(self, table: str, name: str) -> None:
            dropped_columns.append((table, name))

    fake_op = _FakeOp()
    # The migration uses ``sa.Column(...)`` directly — let the real
    # sqlalchemy types instantiate, just replace ``op``.
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        module.upgrade()

        assert len(added_columns) == 1
        table, column = added_columns[0]
        assert table == "conversations"
        assert column.name == "last_message_at"
        assert column.nullable is True

        backfill = " ".join(raw_sql)
        assert "UPDATE conversations" in backfill
        assert "last_message_at" in backfill
        # MAX(started_at) is the source of truth — must not regress to the
        # naive ``COALESCE(updated_at, created_at)`` form.
        assert "MAX(p.started_at)" in backfill
        assert "COALESCE(updated_at, created_at)" not in backfill
        # Visibility predicate mirrors ``is_user_visible_part``: top-level
        # user / agent_text rows, with the three suppression flags excluded.
        assert "p.part_type IN ('user', 'agent_text')" in backfill
        assert "p.parent_call_id IS NULL" in backfill
        for flag in ("ui_hidden", "hidden", "injected"):
            assert f"'{flag}'" in backfill
        # Truthy decoder must mirror the runtime ``is_user_visible_part``:
        # ``value.strip().lower() in {'true', '1', 'yes'}``. A case-sensitive
        # comparison would let 'True' / 'TRUE' / ' yes ' rows slip through
        # the backfill and bump ``last_message_at`` for hidden parts.
        assert "LOWER(TRIM(p.extra_metadata->>'ui_hidden'))" in backfill
        assert "LOWER(TRIM(p.extra_metadata->>'hidden'))" in backfill
        assert "LOWER(TRIM(p.extra_metadata->>'injected'))" in backfill
        assert "'yes'" in backfill
        # Zero-visible-part conversations must fall back to created_at so
        # the column is never NULL after upgrade.
        assert "c.created_at" in backfill

        dropped_columns.clear()
        module.downgrade()
        assert dropped_columns == [("conversations", "last_message_at")]
    finally:
        # Restore real module ``op`` so other tests importing the migration
        # don't see the patched stub.
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]
