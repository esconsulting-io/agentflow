from contextlib import nullcontext
from importlib import import_module, reload


class _FakeMigrationContext:
    @staticmethod
    def autocommit_block():
        return nullcontext()


class _FakeOp:
    def __init__(self, *, index_definitions=None, index_validity=None, duplicate_count: int = 0) -> None:
        self.statements: list[str] = []
        self.scalar_statements: list[str] = []
        self.index_definitions = dict(index_definitions or {})
        self.index_validity = dict(index_validity or {})
        self.duplicate_count = duplicate_count

    @staticmethod
    def add_column(*_args, **_kwargs) -> None:
        return None

    @staticmethod
    def create_index(*_args, **_kwargs) -> None:
        return None

    @staticmethod
    def create_table(*_args, **_kwargs) -> None:
        return None

    def execute(self, statement) -> None:
        self.statements.append(str(statement))

    def get_bind(self):
        return self

    def scalar(self, statement, params=None):
        sql = str(statement)
        self.scalar_statements.append(sql)
        if "FROM pg_indexes" in sql:
            return self.index_definitions.get(params["index_name"])
        if "FROM pg_index" in sql:
            return self.index_validity.get(params["index_name"])
        if "HAVING COUNT(*) > 1" in sql:
            return self.duplicate_count
        raise AssertionError(f"unexpected scalar SQL: {sql}")

    @staticmethod
    def get_context() -> _FakeMigrationContext:
        return _FakeMigrationContext()


def test_runtime_scope_partition_indexes_are_built_without_blocking_hot_table_writes(monkeypatch) -> None:
    snapshots = reload(import_module("migrations.versions.0192_conversation_scope_partition"))
    conversations = reload(import_module("migrations.versions.0192a_conversation_scope_indexes"))
    memories = reload(import_module("migrations.versions.0193_memory_scope_partition"))
    memory_index = reload(import_module("migrations.versions.0193a_memory_scope_index"))
    snapshots_op = _FakeOp()
    conversations_op = _FakeOp(
        index_definitions={
            "ix_conversations_owner_origin_origin_id": (
                "CREATE UNIQUE INDEX ix_conversations_owner_origin_origin_id ON conversations "
                "USING btree (owner_user_id, origin_type, origin_id) WHERE (origin_id IS NOT NULL)"
            )
        }
    )
    memories_op = _FakeOp()
    memory_index_op = _FakeOp()
    monkeypatch.setattr(snapshots, "op", snapshots_op)
    monkeypatch.setattr(conversations, "op", conversations_op)
    monkeypatch.setattr(memories, "op", memories_op)
    monkeypatch.setattr(memory_index, "op", memory_index_op)

    snapshots.upgrade()
    conversations.upgrade()
    memories.upgrade()
    memory_index.upgrade()

    snapshot_sql = "\n".join(snapshots_op.statements)
    conversation_sql = "\n".join(conversations_op.statements)
    memory_sql = "\n".join(memories_op.statements)
    memory_index_sql = "\n".join(memory_index_op.statements)
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversations_scope_partition_key" in conversation_sql
    assert (
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ix_conversations_owner_origin_origin_id_scoped"
        in conversation_sql
    )
    assert "DROP INDEX CONCURRENTLY IF EXISTS ix_conversations_owner_origin_origin_id" in conversation_sql
    assert "CONCURRENTLY" not in snapshot_sql
    assert "CONCURRENTLY" not in memory_sql
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_owner_partition_kind" in memory_index_sql


def test_memory_scope_column_upgrade_is_safe_when_prior_0189_committed_without_stamp(monkeypatch) -> None:
    migration = reload(import_module("migrations.versions.0193_memory_scope_partition"))
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.statements == ["ALTER TABLE memories ADD COLUMN IF NOT EXISTS scope_partition_key TEXT"]


def test_conversation_scope_index_upgrade_is_idempotent_after_final_rename(monkeypatch) -> None:
    migration = reload(import_module("migrations.versions.0192a_conversation_scope_indexes"))
    fake_op = _FakeOp(
        index_definitions={
            "ix_conversations_owner_origin_origin_id": (
                "CREATE UNIQUE INDEX ix_conversations_owner_origin_origin_id ON conversations "
                "USING btree (owner_user_id, origin_type, origin_id, COALESCE(scope_partition_key, ''::text)) "
                "WHERE (origin_id IS NOT NULL)"
            )
        }
    )
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    sql = "\n".join(fake_op.statements)
    assert "idx_conversations_scope_partition_key" in sql
    assert "ix_conversations_owner_origin_origin_id_scoped" not in sql
    assert "DROP INDEX" not in sql


def test_conversation_scope_index_downgrade_refuses_duplicates_before_ddl(monkeypatch) -> None:
    migration = reload(import_module("migrations.versions.0192a_conversation_scope_indexes"))
    fake_op = _FakeOp(duplicate_count=1)
    monkeypatch.setattr(migration, "op", fake_op)

    import pytest

    with pytest.raises(RuntimeError, match="irreversible while scoped duplicate conversations exist"):
        migration.downgrade()

    assert fake_op.statements == []


def test_conversation_scope_index_downgrade_duplicate_check_matches_legacy_null_semantics(monkeypatch) -> None:
    migration = reload(import_module("migrations.versions.0192a_conversation_scope_indexes"))
    fake_op = _FakeOp(duplicate_count=0)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.downgrade()

    duplicate_sql = next(sql for sql in fake_op.scalar_statements if "HAVING COUNT(*) > 1" in sql)
    assert "owner_user_id IS NOT NULL" in duplicate_sql
    assert "origin_type IS NOT NULL" in duplicate_sql


def test_memory_scope_index_upgrade_rebuilds_invalid_interrupted_index(monkeypatch) -> None:
    migration = reload(import_module("migrations.versions.0193a_memory_scope_index"))
    fake_op = _FakeOp(index_validity={"idx_memories_owner_partition_kind": False})
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.statements == [
        "DROP INDEX CONCURRENTLY IF EXISTS idx_memories_owner_partition_kind",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_owner_partition_kind "
        "ON memories (owner_user_id, scope_partition_key, kind) WHERE deleted_at IS NULL",
    ]


def test_conversation_scope_index_upgrade_rebuilds_invalid_concurrent_indexes(monkeypatch) -> None:
    migration = reload(import_module("migrations.versions.0192a_conversation_scope_indexes"))
    fake_op = _FakeOp(
        index_definitions={
            "ix_conversations_owner_origin_origin_id": (
                "CREATE UNIQUE INDEX ix_conversations_owner_origin_origin_id ON conversations "
                "USING btree (owner_user_id, origin_type, origin_id) WHERE (origin_id IS NOT NULL)"
            )
        },
        index_validity={
            "idx_conversations_scope_partition_key": False,
            "ix_conversations_owner_origin_origin_id_scoped": False,
        },
    )
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.statements[:2] == [
        "DROP INDEX CONCURRENTLY IF EXISTS idx_conversations_scope_partition_key",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversations_scope_partition_key "
        "ON conversations (scope_partition_key) WHERE scope_partition_key IS NOT NULL",
    ]
    scoped_drop = "DROP INDEX CONCURRENTLY IF EXISTS ix_conversations_owner_origin_origin_id_scoped"
    scoped_create = next(
        statement
        for statement in fake_op.statements
        if statement.startswith("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS")
    )
    assert fake_op.statements.index(scoped_drop) < fake_op.statements.index(scoped_create)
