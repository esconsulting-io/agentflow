"""A populated tenant keeps image access, explicit denials and unrelated model choices through retirement."""

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_retirement_moves_only_saved_image_choices_and_preserves_denials(monkeypatch):
    migration = importlib.import_module("agentflow_core.migrations.versions.0446_retire_gpt_image_15")
    old, new, other = "openai/gpt-image-1.5", "openai/gpt-image-2.6-flare", "gemini/gemini-3.1-flash-image"
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("""CREATE TEMP TABLE tenant_config (
                id int, default_image_generation_model text, llm_enabled_models jsonb, llm_disabled_models jsonb
            )""")
            )
            connection.execute(sa.text("CREATE TEMP TABLE llm_configurations (allowed_models jsonb)"))
            connection.execute(sa.text("CREATE TEMP TABLE tools (name text, configuration jsonb)"))
            connection.execute(
                sa.text("""INSERT INTO tenant_config VALUES
                    (1, :old, CAST(:enabled AS jsonb), '[]'),
                    (2, :other, '[]', CAST(:disabled AS jsonb)),
                    (3, NULL, '[]', '[]')"""),
                {"old": old, "other": other, "enabled": json.dumps([other, old, new]), "disabled": json.dumps([old])},
            )
            connection.execute(
                sa.text("INSERT INTO llm_configurations VALUES (CAST(:allowed AS jsonb)), ('[]')"),
                {"allowed": json.dumps([other, old])},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tools VALUES ('generate_image', CAST(:config AS jsonb)), "
                    "('other', CAST(:custom_config AS jsonb)), ('unchanged', CAST(:unchanged AS jsonb)), "
                    "('no_locks', CAST(:no_locks AS jsonb))"
                ),
                {
                    "config": json.dumps({"locked_arguments": {"model": old, "quality": "high"}}),
                    "custom_config": json.dumps({"locked_arguments": {"image_model": old, "count": 1}}),
                    "unchanged": json.dumps({"locked_arguments": {"model": other}}),
                    "no_locks": json.dumps({"timeout": 20}),
                },
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            migration.upgrade()
            migration.downgrade()
            assert connection.execute(sa.text("SELECT * FROM tenant_config ORDER BY id")).all() == [
                (1, new, [other, new], []),
                (2, other, [], [new]),
                (3, None, [], []),
            ]
            assert connection.execute(
                sa.text(
                    "SELECT allowed_models FROM llm_configurations ORDER BY jsonb_array_length(allowed_models) DESC"
                )
            ).all() == [
                ([other, new],),
                ([],),
            ]
            assert dict(connection.execute(sa.text("SELECT name, configuration FROM tools")).all()) == {
                "generate_image": {"locked_arguments": {"model": new, "quality": "high"}},
                "other": {"locked_arguments": {"image_model": new, "count": 1}},
                "unchanged": {"locked_arguments": {"model": other}},
                "no_locks": {"timeout": 20},
            }
    finally:
        engine.dispose()
