from contextlib import nullcontext
from importlib import import_module, reload

import pytest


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
    snapshots = reload(import_module("agentflow_core.migrations.versions.0192_conversation_scope_partition"))
    conversations = reload(import_module("agentflow_core.migrations.versions.0192a_conversation_scope_indexes"))
    memories = reload(import_module("agentflow_core.migrations.versions.0193_memory_scope_partition"))
    memory_index = reload(import_module("agentflow_core.migrations.versions.0193a_memory_scope_index"))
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
    migration = reload(import_module("agentflow_core.migrations.versions.0193_memory_scope_partition"))
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.statements == ["ALTER TABLE memories ADD COLUMN IF NOT EXISTS scope_partition_key TEXT"]


def test_conversation_scope_index_upgrade_is_idempotent_after_final_rename(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0192a_conversation_scope_indexes"))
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
    migration = reload(import_module("agentflow_core.migrations.versions.0192a_conversation_scope_indexes"))
    fake_op = _FakeOp(duplicate_count=1)
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match="irreversible while scoped duplicate conversations exist"):
        migration.downgrade()

    assert fake_op.statements == []


class _WikiMigrationOp:
    def __init__(
        self,
        *,
        scoped_row_exists: bool = False,
        duplicate_exists: bool = False,
        column_exists: bool = True,
        constraints: set[str] | None = None,
        index_validity: dict[str, bool | None] | None = None,
    ) -> None:
        self.scoped_row_exists = scoped_row_exists
        self.duplicate_exists = duplicate_exists
        self.column_exists = column_exists
        self.constraints = constraints or {"pk_wiki_pages_owner_partition_path"}
        self.index_validity = index_validity or {}
        self.scalar_calls: list[tuple[str, object | None]] = []
        self.ddl_calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def get_bind(self):
        return self

    def scalar(self, statement, params=None):
        sql = str(statement)
        self.scalar_calls.append((sql, params))
        if "information_schema.columns" in sql:
            return self.column_exists
        if "FROM pg_constraint" in sql:
            return params["constraint_name"] in self.constraints
        if "FROM pg_index" in sql:
            return self.index_validity.get(params["index_name"])
        if "scope_partition_key <>" in sql:
            return self.scoped_row_exists
        if "HAVING count(*) > 1" in sql:
            return self.duplicate_exists
        raise AssertionError(f"unexpected scalar SQL: {sql}")

    def drop_constraint(self, *args, **kwargs) -> None:
        self.ddl_calls.append(("drop_constraint", args, kwargs))

    def execute(self, statement) -> None:
        self.ddl_calls.append(("execute", (str(statement),), {}))

    def drop_column(self, *args, **kwargs) -> None:
        self.ddl_calls.append(("drop_column", args, kwargs))

    @staticmethod
    def get_context() -> _FakeMigrationContext:
        return _FakeMigrationContext()


def test_personal_wiki_partition_downgrade_refuses_any_scoped_row_before_ddl(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0243_personal_wiki_scope_partition"))
    fake_op = _WikiMigrationOp(scoped_row_exists=True)
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match="after scoped Wiki rows have been written"):
        migration.downgrade()

    assert fake_op.ddl_calls == []
    query, params = next(call for call in fake_op.scalar_calls if "scope_partition_key <>" in call[0])
    assert "scope_partition_key <> :unpartitioned_scope_partition_key" in query
    assert params == {
        "unpartitioned_scope_partition_key": migration.UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY,
    }


def test_personal_wiki_partition_downgrade_allows_legacy_only_rows(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0243_personal_wiki_scope_partition"))
    fake_op = _WikiMigrationOp(scoped_row_exists=False, duplicate_exists=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.downgrade()

    assert [call[0] for call in fake_op.ddl_calls] == [
        "execute",
        "drop_constraint",
        "execute",
        "execute",
    ]
    assert "CREATE UNIQUE INDEX CONCURRENTLY" in fake_op.ddl_calls[0][1][0]
    assert "PRIMARY KEY USING INDEX" in fake_op.ddl_calls[2][1][0]
    assert "DROP COLUMN IF EXISTS" in fake_op.ddl_calls[3][1][0]


def test_personal_wiki_partition_upgrade_recovers_an_interrupted_concurrent_index(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0243_personal_wiki_scope_partition"))
    fake_op = _WikiMigrationOp(
        constraints={"pk_wiki_pages_owner_path"},
        index_validity={migration.UPGRADE_INDEX_NAME: False},
    )
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    sql = "\n".join(call[1][0] for call in fake_op.ddl_calls if call[0] == "execute")
    assert "ADD COLUMN IF NOT EXISTS scope_partition_key" in sql
    assert f"DROP INDEX CONCURRENTLY IF EXISTS {migration.UPGRADE_INDEX_NAME}" in sql
    assert f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {migration.UPGRADE_INDEX_NAME}" in sql
    assert "PRIMARY KEY USING INDEX" in sql


def test_personal_wiki_partition_upgrade_is_idempotent_after_constraint_swap(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0243_personal_wiki_scope_partition"))
    fake_op = _WikiMigrationOp(constraints={migration.UPGRADE_PRIMARY_KEY})
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    sql = "\n".join(call[1][0] for call in fake_op.ddl_calls if call[0] == "execute")
    assert "ADD COLUMN IF NOT EXISTS scope_partition_key" in sql
    assert "CREATE UNIQUE INDEX" not in sql
    assert all(call[0] != "drop_constraint" for call in fake_op.ddl_calls)


class _MaintenanceClaimScopeMigrationOp:
    def __init__(self, *, scoped_claim_exists: bool) -> None:
        self.scoped_claim_exists = scoped_claim_exists
        self.ddl_calls: list[str] = []

    def get_bind(self):
        return self

    def scalar(self, _statement):
        self.ddl_calls.append("active_claim_check")
        return self.scoped_claim_exists

    def execute(self, statement) -> None:
        self.ddl_calls.append(str(statement))

    def add_column(self, *_args, **_kwargs) -> None:
        self.ddl_calls.append("add_column")

    def drop_constraint(self, *_args, **_kwargs) -> None:
        self.ddl_calls.append("drop_constraint")

    def drop_column(self, *_args, **_kwargs) -> None:
        self.ddl_calls.append("drop_column")

    def get_context(self):
        migration_op = self

        class _Context:
            @staticmethod
            def autocommit_block():
                class _AutocommitBlock:
                    def __enter__(self):
                        migration_op.ddl_calls.append("autocommit_enter")

                    def __exit__(self, *_args):
                        migration_op.ddl_calls.append("autocommit_exit")

                return _AutocommitBlock()

        return _Context()


def test_maintenance_claim_scope_upgrade_bounds_lock_time_and_validates_safely(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0244_maintenance_claim_scope_partition"))
    fake_op = _MaintenanceClaimScopeMigrationOp(scoped_claim_exists=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert migration.revision == "0244_maintenance_claim_scope_partition"
    assert migration.down_revision == "0243_personal_wiki_scope_partition"
    sql = "\n".join(fake_op.ddl_calls)
    assert "SET LOCAL lock_timeout = '5s'" in sql
    assert "SET LOCAL statement_timeout = '30s'" in sql
    assert "ADD COLUMN IF NOT EXISTS claim_scope_partition_key TEXT" in sql
    assert "maintenance_claim_scope_check" in sql
    assert "NOT VALID" in sql
    assert "VALIDATE CONSTRAINT maintenance_claim_scope_check" in sql
    validate_index = next(index for index, call in enumerate(fake_op.ddl_calls) if "VALIDATE CONSTRAINT" in call)
    assert fake_op.ddl_calls.index("autocommit_enter") < validate_index
    assert validate_index < fake_op.ddl_calls.index("autocommit_exit")
    assert "SET lock_timeout = DEFAULT" in fake_op.ddl_calls
    assert "SET statement_timeout = DEFAULT" in fake_op.ddl_calls


def test_maintenance_claim_scope_downgrade_refuses_an_active_scoped_claim(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0244_maintenance_claim_scope_partition"))
    fake_op = _MaintenanceClaimScopeMigrationOp(scoped_claim_exists=True)
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match="while a scoped claim is active"):
        migration.downgrade()

    assert fake_op.ddl_calls == [
        "SET LOCAL lock_timeout = '5s'",
        "SET LOCAL statement_timeout = '30s'",
        "LOCK TABLE conversation_maintenance_progress IN ACCESS EXCLUSIVE MODE",
        "active_claim_check",
    ]


def test_maintenance_claim_scope_downgrade_allows_no_scoped_claims(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0244_maintenance_claim_scope_partition"))
    fake_op = _MaintenanceClaimScopeMigrationOp(scoped_claim_exists=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.downgrade()

    assert fake_op.ddl_calls == [
        "SET LOCAL lock_timeout = '5s'",
        "SET LOCAL statement_timeout = '30s'",
        "LOCK TABLE conversation_maintenance_progress IN ACCESS EXCLUSIVE MODE",
        "active_claim_check",
        "drop_constraint",
        "drop_column",
        "SET LOCAL lock_timeout = DEFAULT",
        "SET LOCAL statement_timeout = DEFAULT",
    ]


def test_conversation_scope_index_downgrade_duplicate_check_matches_legacy_null_semantics(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0192a_conversation_scope_indexes"))
    fake_op = _FakeOp(duplicate_count=0)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.downgrade()

    duplicate_sql = next(sql for sql in fake_op.scalar_statements if "HAVING COUNT(*) > 1" in sql)
    assert "owner_user_id IS NOT NULL" in duplicate_sql
    assert "origin_type IS NOT NULL" in duplicate_sql


def test_memory_scope_index_upgrade_rebuilds_invalid_interrupted_index(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0193a_memory_scope_index"))
    fake_op = _FakeOp(index_validity={"idx_memories_owner_partition_kind": False})
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.statements == [
        "DROP INDEX CONCURRENTLY IF EXISTS idx_memories_owner_partition_kind",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_owner_partition_kind "
        "ON memories (owner_user_id, scope_partition_key, kind) WHERE deleted_at IS NULL",
    ]


def test_conversation_scope_index_upgrade_rebuilds_invalid_concurrent_indexes(monkeypatch) -> None:
    migration = reload(import_module("agentflow_core.migrations.versions.0192a_conversation_scope_indexes"))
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
