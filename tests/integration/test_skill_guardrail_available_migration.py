"""Migration 0327 folds the guardrail switches into ``available`` and renames the skills column, reversibly."""

from __future__ import annotations

import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0326_slack_workspace_access"
_REVISION = "0327_skill_guardrail_available"
# (enabled, available_in_catalog) for every combination of the two guardrail flags.
_COMBINATIONS = {
    "flags_on_on": (True, True),
    "flags_on_off": (True, False),
    "flags_off_on": (False, True),
    "flags_off_off": (False, False),
}
_FIXTURE_ROWS = sa.text("SELECT slug, available FROM guardrails WHERE slug = ANY(:slugs)")


def _columns(connection: sa.Connection, table: str) -> set[str]:
    return set(
        connection.execute(
            sa.text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
            {"table": table},
        ).scalars()
    )


def test_upgrade_and_downgrade_preserve_switch_values() -> None:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"available_migration_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    skills = {"skill-on": True, "skill-off": False}
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, _BEFORE)
        with engine.begin() as connection:
            for slug, (enabled, in_catalog) in _COMBINATIONS.items():
                connection.execute(
                    sa.text(
                        "INSERT INTO guardrails (id, slug, label, evaluator_type, replacement_message, cadence, "
                        "default_replacement_message, default_cadence, enabled, default_enabled, available_in_catalog) "
                        "VALUES (:id, :slug, :slug, 'deterministic', 'Blocked.', 'every_turn', 'Blocked.', "
                        "'every_turn', :enabled, true, :in_catalog)"
                    ),
                    {"id": uuid4(), "slug": slug, "enabled": enabled, "in_catalog": in_catalog},
                )
            for skill_name, enabled in skills.items():
                connection.execute(
                    sa.text(
                        "INSERT INTO skills (id, name, description, body, enabled) "
                        "VALUES (:id, :name, 'Fixture', 'Body', :enabled)"
                    ),
                    {"id": uuid4(), "name": skill_name, "enabled": enabled},
                )

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert {"enabled", "default_enabled", "available_in_catalog"}.isdisjoint(_columns(connection, "guardrails"))
            assert "enabled" not in _columns(connection, "skills")
            guardrails = dict(connection.execute(_FIXTURE_ROWS.bindparams(slugs=list(_COMBINATIONS))).tuples().all())
            assert guardrails == {slug: enabled and in_catalog for slug, (enabled, in_catalog) in _COMBINATIONS.items()}
            assert (
                dict(
                    connection.execute(sa.text("SELECT name, available FROM skills WHERE name LIKE 'skill-o%'"))
                    .tuples()
                    .all()
                )
                == skills
            )

        command.downgrade(config, _BEFORE)
        with engine.connect() as connection:
            assert "available" not in _columns(connection, "guardrails")
            restored = {
                row.slug: (row.enabled, row.available_in_catalog, row.default_enabled)
                for row in connection.execute(
                    sa.text(
                        "SELECT slug, enabled, available_in_catalog, default_enabled FROM guardrails "
                        "WHERE slug = ANY(:slugs)"
                    ),
                    {"slugs": list(_COMBINATIONS)},
                )
            }
            assert restored == {
                slug: (enabled and in_catalog, enabled and in_catalog, True)
                for slug, (enabled, in_catalog) in _COMBINATIONS.items()
            }
            assert (
                dict(
                    connection.execute(sa.text("SELECT name, enabled FROM skills WHERE name LIKE 'skill-o%'"))
                    .tuples()
                    .all()
                )
                == skills
            )

        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert (
                dict(
                    connection.execute(sa.text("SELECT name, available FROM skills WHERE name LIKE 'skill-o%'"))
                    .tuples()
                    .all()
                )
                == skills
            )
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
