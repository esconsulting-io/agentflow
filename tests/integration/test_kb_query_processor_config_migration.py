"""Migration 0380 removes the unread ``query_processor_config`` key from stored knowledge-base configs."""

import importlib
import json
import os
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.knowledge]

_WITH_KEY = {"embedding_model": "openai/text-embedding-3-small", "query_processor_config": {"hyde": {"n": 2}}}
_WITHOUT_KEY = {"embedding_model": "openai/text-embedding-3-small", "reranker_top_n": 10}


def _configs(connection: sa.Connection) -> dict[str, dict]:
    return {str(row.id): row.config for row in connection.execute(sa.text("SELECT id, config FROM knowledge_bases"))}


def test_upgrade_removes_the_key_and_downgrade_restores_an_empty_one() -> None:
    """Fails when the upgrade leaves the key, touches any other key or row, or the downgrade leaves a row without it."""
    migration = importlib.import_module("migrations.versions.0380_drop_kb_query_processor_config")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    with_key, without_key = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        with engine.begin() as connection:
            # A temporary table shadows the tenant table for this session only.
            connection.execute(
                sa.text("CREATE TEMP TABLE knowledge_bases (id uuid PRIMARY KEY, config jsonb NOT NULL)")
            )
            for kb_id, config in ((with_key, _WITH_KEY), (without_key, _WITHOUT_KEY)):
                connection.execute(
                    sa.text("INSERT INTO knowledge_bases VALUES (CAST(:id AS uuid), CAST(:config AS jsonb))"),
                    {"id": kb_id, "config": json.dumps(config)},
                )
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                migration.upgrade()
                upgraded = _configs(connection)
                migration.downgrade()
                downgraded = _configs(connection)
    finally:
        engine.dispose()

    assert upgraded == {with_key: {"embedding_model": "openai/text-embedding-3-small"}, without_key: _WITHOUT_KEY}
    assert downgraded == {
        with_key: {"embedding_model": "openai/text-embedding-3-small", "query_processor_config": {}},
        without_key: {**_WITHOUT_KEY, "query_processor_config": {}},
    }
