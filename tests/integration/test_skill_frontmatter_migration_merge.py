"""Installed skill and enrollment branches can converge without losing stored data."""

from __future__ import annotations

import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_SKILL_HEAD = "0254_skill_frontmatter"
_ENROLLMENT_HEAD = "0258_funder_enrollment_requests"


@pytest.mark.parametrize("installed", [(), (_SKILL_HEAD,), (_ENROLLMENT_HEAD,), (_SKILL_HEAD, _ENROLLMENT_HEAD)])
def test_upgrade_head_preserves_skill_metadata_and_pending_enrollment(installed: tuple[str, ...]) -> None:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"skill_merge_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    skill_id = uuid4()
    frontmatter = {"license": "MIT", "allowed-tools": ["Read"], "vendor": {"nested": [True, None, 2]}}
    enrollment = {"provider": "default", "subject": "pending-preview-enrollment"}
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        for revision in installed:
            command.upgrade(config, revision)
        if installed:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO skills (id, name, description, body) VALUES (:id, :name, :description, :body)"
                    ),
                    {
                        "id": skill_id,
                        "name": f"portable-{uuid4().hex}",
                        "description": "Portable skill",
                        "body": "Keep instructions",
                    },
                )
                if _SKILL_HEAD in installed:
                    connection.execute(
                        sa.text("UPDATE skills SET frontmatter = CAST(:metadata AS jsonb) WHERE id = :id"),
                        {"id": skill_id, "metadata": json.dumps(frontmatter)},
                    )
                if _ENROLLMENT_HEAD in installed:
                    connection.execute(
                        sa.text(
                            "INSERT INTO funder_enrollment_requests "
                            "(tenant_name, subject_key, period_start, environment, context) "
                            "VALUES (:tenant, :subject, '2026-10-01', 'test', CAST(:context AS jsonb))"
                        ),
                        {"tenant": name, "subject": "a" * 64, "context": json.dumps(enrollment)},
                    )

        command.upgrade(config, "head")
        # A no-op reapplication must retain the unified revision and stored data.
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all() == [
                ScriptDirectory.from_config(config).get_current_head()
            ]
            assert (
                connection.execute(sa.text("SELECT to_regclass('funder_enrollment_requests')")).scalar_one()
                == "funder_enrollment_requests"
            )
            if installed:
                row = connection.execute(
                    sa.text("SELECT body, frontmatter FROM skills WHERE id = :id"), {"id": skill_id}
                ).one()
                assert row == ("Keep instructions", frontmatter if _SKILL_HEAD in installed else {})
            if _ENROLLMENT_HEAD in installed:
                assert (
                    connection.execute(
                        sa.text("SELECT context FROM funder_enrollment_requests WHERE subject_key = :subject"),
                        {"subject": "a" * 64},
                    ).scalar_one()
                    == enrollment
                )
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
