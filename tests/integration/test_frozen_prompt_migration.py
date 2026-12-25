"""Hash-bound frozen execution must match the original populated migration effects on both retained histories."""

from pathlib import Path
from uuid import uuid4

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.runtime.migration import RevisionStep
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.database.connection import get_database
from agentflow_core.migrations.reconciled_history import reconciled_steps

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]
ROOT = Path(__file__).resolve().parents[2]
REVISION = "0131_prompt_builder_authoring"


@pytest.mark.parametrize("consumer_head", ["0280_eval_lab_configurations", "0373_remove_openweather_integration"])
@pytest.mark.parametrize("invalid", [False, True])
async def test_frozen_prompt_upgrade_preserves_populated_original_effects(processing_tenant, consumer_head, invalid):
    with migration_imports():
        script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
        assert REVISION in {revision.revision for revision in script.iterate_revisions(consumer_head, "base")}
        revision = script.get_revision(REVISION)
    schemas = ["prompt_original_" + uuid4().hex, "prompt_frozen_" + uuid4().hex]
    db = await get_database()

    @migration_imports()
    def exercise(connection):
        snapshots, errors = [], []
        for index, schema in enumerate(schemas):
            connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(sa.text("SELECT set_config('search_path',:path,true)"), {"path": f"{schema},public"})
            for statement in (
                "CREATE TABLE agents(id varchar(255) PRIMARY KEY)",
                "CREATE TABLE prompt_configs(id text PRIMARY KEY,user_id text,"
                "static_block_ids jsonb,dynamic_block_ids jsonb)",
                "CREATE TABLE prompt_blocks(id text PRIMARY KEY,name text,body text,"
                "block_type text,is_active boolean,agents jsonb)",
                "CREATE UNIQUE INDEX idx_prompt_blocks_active_name ON prompt_blocks(name) WHERE is_active IS TRUE",
                "INSERT INTO agents VALUES('owner')",
                'INSERT INTO prompt_configs VALUES(\'config\',NULL,\'["shared","common"]\',\'["common","dynamic"]\')',
            ):
                connection.execute(sa.text(statement))
            body = "Hello {{ missing_field }}" if invalid else "Hello {{ user_name }} from {{ tenant_name }}"
            connection.execute(
                sa.text(
                    "INSERT INTO prompt_blocks VALUES('active','greeting',:body,'dynamic',true,'[]'),"
                    "('inactive','not-active','{{ unused_field }}','dynamic',false,'[]')"
                ),
                {"body": body},
            )
            context = MigrationContext.configure(connection, opts={"script": script})
            if index == 0:
                upgrade = revision.module.upgrade
            else:
                step = RevisionStep(script.revision_map, revision, is_upgrade=True)
                selected = list(
                    reconciled_steps(lambda _heads, _context, step=step: [step])(
                        ("0130_canonical_tool_source",), context
                    )
                )
                assert selected[0].revision.revision == REVISION
                upgrade = selected[0].migration_fn
                assert upgrade.__module__ == "agentflow_core.migrations.frozen_0131_prompt_builder_v1"
            with Operations.context(context):
                if invalid:
                    with pytest.raises(RuntimeError, match="not valid user templates") as error:
                        upgrade()
                    errors.append(str(error.value))
                else:
                    upgrade()
            inspector = sa.inspect(connection)
            snapshots.append(
                {
                    "rows": {
                        name: connection.execute(sa.text(f"SELECT row_to_json(t) FROM {name} t ORDER BY id"))
                        .scalars()
                        .all()
                        for name in ("agents", "prompt_configs", "prompt_blocks")
                    },
                    "columns": {
                        name: [
                            (column["name"], str(column["type"]), column["nullable"], column["default"])
                            for column in inspector.get_columns(name, schema=schema)
                        ]
                        for name in ("agents", "prompt_configs", "prompt_blocks")
                    },
                    "constraints": connection.execute(
                        sa.text(
                            "SELECT c.conname,c.contype,pg_get_constraintdef(c.oid) FROM pg_constraint c "
                            "JOIN pg_namespace n ON n.oid=c.connamespace WHERE n.nspname=:schema ORDER BY c.conname"
                        ),
                        {"schema": schema},
                    ).all(),
                    "indexes": connection.execute(
                        sa.text(
                            "SELECT indexname,substring(indexdef from 'USING .*') FROM pg_indexes "
                            "WHERE schemaname=:schema ORDER BY indexname"
                        ),
                        {"schema": schema},
                    ).all(),
                }
            )
        assert snapshots[0] == snapshots[1]
        if invalid:
            assert errors[0] == errors[1]
        else:
            assert snapshots[1]["rows"]["prompt_configs"][0]["block_ids"] == ["shared", "common", "dynamic"]
            assert snapshots[1]["rows"]["agents"][0]["prompt_authority"] == "legacy"

    async with db.engine.begin() as connection:
        await connection.run_sync(exercise)
