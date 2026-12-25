"""Image-model consolidation preserves choices or refuses an ambiguous cutover."""

import importlib
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize(
    ("choices", "default", "conflict"),
    [
        ([], None, False),
        (["google-image"], None, False),
        (["google-image"], "google-image", False),
        (["google-image", "openai-image"], None, True),
        (["google-image"], "openai-image", True),
    ],
)
def test_consolidation_preserves_choices_or_refuses_conflict(monkeypatch, choices, default, conflict):
    migration = importlib.import_module("agentflow_core.migrations.versions.0325_tool_owned_image_model")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TEMP TABLE agents (image_generation_model text)"))
            connection.execute(
                sa.text("CREATE TEMP TABLE tenant_config (id uuid PRIMARY KEY, default_image_generation_model text)")
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tenant_config VALUES ('00000000-0000-0000-0000-000000000002', NULL), "
                    "('00000000-0000-0000-0000-000000000003', NULL)"
                )
            )
            if default is not None:
                connection.execute(
                    sa.text("INSERT INTO tenant_config VALUES ('00000000-0000-0000-0000-000000000001', :model)"),
                    {"model": default},
                )
            for model in choices:
                connection.execute(sa.text("INSERT INTO agents VALUES (:model)"), {"model": model})
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            if conflict:
                with pytest.raises(RuntimeError, match="Conflicting image-model choices"):
                    migration.upgrade()
                assert (
                    connection.execute(sa.text("SELECT image_generation_model FROM agents")).scalars().all() == choices
                )
            else:
                migration.upgrade()
                assert connection.execute(
                    sa.text(
                        "SELECT default_image_generation_model FROM tenant_config "
                        "WHERE default_image_generation_model IS NOT NULL"
                    )
                ).scalar_one_or_none() == (default or (choices[0] if choices else None))
                assert (
                    connection.execute(
                        sa.text(
                            "SELECT attname FROM pg_attribute WHERE attrelid='pg_temp.agents'::regclass "
                            "AND attname='image_generation_model' AND NOT attisdropped"
                        )
                    ).all()
                    == []
                )
    finally:
        engine.dispose()
