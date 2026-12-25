"""Real PostgreSQL proof of the single-location status migration."""

import importlib
import json
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
def migration_connection(monkeypatch):
    migration = importlib.import_module("agentflow_core.migrations.versions.0282_kb_processing_status")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    with engine.connect() as connection:
        connection.execute(sa.text("CREATE TEMP TABLE knowledge_bases (id uuid PRIMARY KEY, config jsonb)"))
        connection.commit()
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        yield migration, connection
        connection.rollback()
    engine.dispose()


def _insert(connection, config):
    identity = uuid4()
    connection.execute(
        sa.text("INSERT INTO knowledge_bases VALUES (:id, CAST(:config AS jsonb))"),
        {"id": identity, "config": json.dumps(config)},
    )
    return identity


def test_migration_moves_status_without_changing_other_config_and_is_idempotent(migration_connection):
    migration, connection = migration_connection
    identities = {}
    for status in ("completed", "complete", "ready", "processing", "failed", "", None):
        identities[status] = _insert(
            connection,
            {
                "source_type": "website",
                "source_config": {
                    "website": {"processing_status": status, "crawl_delay": 2, "processing_error": "preserved"},
                    "needs_reindex": True,
                },
                "cache_fingerprint": "unchanged",
            },
        )
    unknown = _insert(connection, {"source_type": "file"})
    equivalent = _insert(
        connection,
        {
            "source_config": {
                "processing_status": "ready",
                "website": {"processing_status": "complete", "max_crawl_pages": 25},
            }
        },
    )
    migration.upgrade()
    first = dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all())
    for status, identity in identities.items():
        expected = "ready" if status in ("completed", "complete") else status or None
        assert first[identity] == {
            "source_type": "website",
            "source_config": {
                "processing_status": expected,
                "website": {"crawl_delay": 2, "processing_error": "preserved"},
                "needs_reindex": True,
            },
            "cache_fingerprint": "unchanged",
        }
    assert first[unknown] == {"source_type": "file", "source_config": {"processing_status": None}}
    assert first[equivalent] == {"source_config": {"processing_status": "ready", "website": {"max_crawl_pages": 25}}}
    migration.upgrade()
    assert dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all()) == first
    migration.downgrade()
    assert dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all()) == first


def test_conflicting_status_aborts_without_partially_migrating_rows(migration_connection):
    migration, connection = migration_connection
    identities = [
        _insert(connection, {"source_config": {"website": {"processing_status": "completed"}}}),
        _insert(
            connection,
            {"source_config": {"processing_status": "failed", "website": {"processing_status": "completed"}}},
        ),
    ]
    connection.commit()
    original = dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all())
    with pytest.raises(RuntimeError, match="Conflicting knowledge-base processing statuses"):
        migration.upgrade()
    connection.rollback()
    assert dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all()) == original
    assert set(original) == set(identities)


def test_migration_rejects_malformed_status_without_changing_data(migration_connection):
    migration, connection = migration_connection
    identity = _insert(connection, {"source_config": {"website": {"processing_status": {"ready": True}}}})
    connection.commit()
    with pytest.raises(RuntimeError, match="Malformed knowledge-base processing status"):
        migration.upgrade()
    connection.rollback()
    assert connection.execute(
        sa.text("SELECT config FROM knowledge_bases WHERE id=:id"), {"id": identity}
    ).scalar_one() == {"source_config": {"website": {"processing_status": {"ready": True}}}}
