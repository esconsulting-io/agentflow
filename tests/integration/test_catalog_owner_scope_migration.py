"""Creation ownership survives legacy classification and refuses unsafe rollback."""

import importlib
import json
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
def migration_state(monkeypatch):
    migration = importlib.reload(importlib.import_module("migrations.versions.0265_catalog_owner_scope"))
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            for table in ("skills", "artifacts"):
                connection.execute(sa.text(f"CREATE TEMP TABLE {table} (id uuid PRIMARY KEY)"))
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE scoped_resource_bindings (provider text NOT NULL, "
                    "resource_type text NOT NULL, resource_id text NOT NULL, binding_document jsonb NOT NULL)"
                )
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            yield migration, connection
    finally:
        engine.dispose()


def _legacy_definition(connection, table, kind, *, receipts):
    resource_id = str(uuid4())
    connection.execute(sa.text(f"INSERT INTO {table} (id) VALUES (CAST(:id AS uuid))"), {"id": resource_id})
    for scope_type, scope_id in receipts:
        connection.execute(
            sa.text("INSERT INTO scoped_resource_bindings VALUES ('external', :kind, :id, CAST(:document AS jsonb))"),
            {
                "kind": kind,
                "id": resource_id,
                "document": json.dumps(
                    {
                        "scoped_creation": True,
                        "scoped_creation_scope_type": scope_type,
                        "scoped_creation_scope_id": scope_id,
                    }
                ),
            },
        )
    return resource_id


def test_upgrade_preserves_scoped_receipts_and_legacy_rows_and_refuses_owner_loss(migration_state):
    migration, connection = migration_state
    ids = {}
    for table, kind in (("skills", "skill"), ("artifacts", "artifact_type")):
        ids[table] = _legacy_definition(connection, table, kind, receipts=[("hq", "hq-owned"), ("hq", "hq-owned")])
        _legacy_definition(connection, table, kind, receipts=[])
    migration.upgrade()
    for table, owned_id in ids.items():
        owners = dict(connection.execute(sa.text(f"SELECT id::text, owner_scope FROM {table}")).all())
        assert owners[owned_id] == {"provider": "external", "scope_type": "hq", "scope_id": "hq-owned"}
        assert list(owners.values()).count(None) == 1
    with pytest.raises(RuntimeError, match="Cannot discard catalog creation ownership"):
        migration.downgrade()
    assert connection.execute(sa.text("SELECT count(*) FROM artifacts WHERE owner_scope IS NOT NULL")).scalar_one() == 1


@pytest.mark.parametrize(
    "receipts",
    [[("hq", "one"), ("hq", "two")], [("hq", None)], [("hq", " ")]],
    ids=["conflicting", "missing-id", "blank-id"],
)
def test_ambiguous_or_invalid_ownership_rolls_entire_upgrade_back(migration_state, receipts):
    migration, connection = migration_state
    _legacy_definition(connection, "skills", "skill", receipts=[("hq", "valid")])
    _legacy_definition(connection, "artifacts", "artifact_type", receipts=receipts)
    with pytest.raises(RuntimeError, match="Cannot classify artifacts creation ownership"), connection.begin_nested():
        migration.upgrade()
    for table in ("skills", "artifacts"):
        assert (
            connection.execute(
                sa.text(
                    "SELECT count(*) FROM pg_attribute WHERE attrelid = CAST(:table AS regclass) "
                    "AND attname = 'owner_scope' AND NOT attisdropped"
                ),
                {"table": table},
            ).scalar_one()
            == 0
        )


def test_unowned_only_catalog_can_downgrade_without_changing_definitions(migration_state):
    migration, connection = migration_state
    ids = {
        table: _legacy_definition(connection, table, kind, receipts=[])
        for table, kind in (("skills", "skill"), ("artifacts", "artifact_type"))
    }
    migration.upgrade()
    migration.downgrade()
    for table, resource_id in ids.items():
        assert connection.execute(sa.text(f"SELECT id::text FROM {table}")).scalar_one() == resource_id


@pytest.mark.parametrize(
    "owner",
    [
        {},
        {"provider": "external", "scope_type": "hq", "scope_id": "one", "extra": "bad"},
        {"provider": "external", "scope_type": "hq", "scope_id": 1},
        {"provider": "external", "scope_type": "hq", "scope_id": " one"},
    ],
)
def test_owner_constraint_rejects_incomplete_or_inexact_scope_without_mutating_row(migration_state, owner):
    migration, connection = migration_state
    resource_id = _legacy_definition(connection, "artifacts", "artifact_type", receipts=[])
    migration.upgrade()
    with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
        connection.execute(
            sa.text("UPDATE artifacts SET owner_scope = CAST(:owner AS jsonb)"), {"owner": json.dumps(owner)}
        )
    assert connection.execute(sa.text("SELECT id::text, owner_scope FROM artifacts")).one() == (resource_id, None)
