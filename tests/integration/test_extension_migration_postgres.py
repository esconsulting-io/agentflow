from __future__ import annotations

import os
from pathlib import Path
import sys
from types import ModuleType
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from agentflow_core.database.migration_plan import _build_migration_plan
from agentflow_core.extensions import AgentFlowExtension, ExtensionMigrationSet
from agentflow_core.extensions.migrations import (
    alembic_config_for_target,
    extension_migration_schema,
    run_migration_plan,
)
from agentflow_core.extensions.public_ddl_guard import PublicSchemaChangedError
from agentflow_core.migrations.schema_contract import get_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _database_url() -> str:
    raw_url = os.environ.get("DATABASE_URL")
    if not raw_url:
        raise RuntimeError("DATABASE_URL is required for extension migration integration coverage")
    config = Config()
    config.attributes["database_url"] = raw_url
    return get_database_url(config)


def test_extension_lineage_upgrades_downgrades_and_preserves_core_version(tmp_path: Path) -> None:
    token = uuid4().hex[:12]
    extension_id = f"migration-{token}"
    revision = f"migration_{token}_0001"
    module_name = f"extension_migration_{token}"
    versions_root = tmp_path / "versions"
    versions_root.mkdir()
    (versions_root / f"{revision}.py").write_text(
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        f'revision = "{revision}"\n'
        "down_revision = None\n"
        "branch_labels = None\n"
        "depends_on = None\n\n"
        "def upgrade():\n"
        '    op.create_table("extension_probe", sa.Column("id", sa.Integer(), primary_key=True))\n\n'
        "def downgrade():\n"
        '    op.drop_table("extension_probe")\n',
        encoding="utf-8",
    )
    module = ModuleType(module_name)
    module.extension = AgentFlowExtension(
        id=extension_id,
        version="1.0.0",
        migrations=ExtensionMigrationSet(versions_root=versions_root.resolve()),
    )
    sys.modules[module_name] = module
    schema = extension_migration_schema(extension_id)
    database_url = _database_url()
    engine = sa.create_engine(database_url)

    try:
        plan = run_migration_plan(database_url=database_url, module_names=[module_name])
        with engine.begin() as connection:
            core_before = connection.scalar(sa.text("SELECT version_num FROM alembic_version"))

        target = plan.targets[1]
        run_migration_plan(database_url=database_url, module_names=[module_name])

        with engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT to_regclass(:name)"), {"name": f"{schema}.extension_probe"})
            assert connection.scalar(sa.text("SELECT to_regclass('public.extension_probe')")) is None
            assert connection.scalar(sa.text(f'SELECT version_num FROM "{schema}"."alembic_version"')) == revision
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == core_before

        extension_config = alembic_config_for_target(target, database_url=database_url)
        command.downgrade(extension_config, "base")
        with engine.begin() as connection:
            assert (
                connection.scalar(sa.text("SELECT to_regclass(:name)"), {"name": f"{schema}.extension_probe"}) is None
            )
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == core_before

        command.upgrade(extension_config, "head")
        with engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT to_regclass(:name)"), {"name": f"{schema}.extension_probe"})
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == core_before
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
        sys.modules.pop(module_name, None)
        _build_migration_plan.cache_clear()


def test_extension_revision_that_alters_public_ddl_fails_and_rolls_back(tmp_path: Path) -> None:
    """MIG-4/CQ-092: the public-schema DDL guard rejects the offending revision inside its own transaction."""
    token = uuid4().hex[:12]
    extension_id = f"migration-{token}"
    module_name = f"extension_migration_{token}"
    first, second = f"migration_{token}_0001", f"migration_{token}_0002"
    probe_table = f"public_probe_{token}"
    versions_root = tmp_path / "versions"
    versions_root.mkdir()
    (versions_root / f"{first}.py").write_text(
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        f'revision = "{first}"\n'
        "down_revision = None\n"
        "branch_labels = None\n"
        "depends_on = None\n\n"
        "def upgrade():\n"
        '    op.create_table("owned", sa.Column("id", sa.Integer(), primary_key=True))\n\n'
        "def downgrade():\n"
        '    op.drop_table("owned")\n',
        encoding="utf-8",
    )
    (versions_root / f"{second}.py").write_text(
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        f'revision = "{second}"\n'
        f'down_revision = "{first}"\n'
        "branch_labels = None\n"
        "depends_on = None\n\n"
        "def upgrade():\n"
        f'    op.execute("CREATE TABLE public.{probe_table} (id integer)")\n\n'
        "def downgrade():\n"
        "    pass\n",
        encoding="utf-8",
    )
    module = ModuleType(module_name)
    module.extension = AgentFlowExtension(
        id=extension_id,
        version="1.0.0",
        migrations=ExtensionMigrationSet(versions_root=versions_root.resolve()),
    )
    sys.modules[module_name] = module
    schema = extension_migration_schema(extension_id)
    database_url = _database_url()
    engine = sa.create_engine(database_url)

    try:
        with pytest.raises(PublicSchemaChangedError, match=probe_table):
            run_migration_plan(database_url=database_url, module_names=[module_name])
        with engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT to_regclass(:name)"), {"name": f"public.{probe_table}"}) is None
            # One transaction per revision: the first revision committed, the offending one rolled back.
            assert connection.scalar(sa.text("SELECT to_regclass(:name)"), {"name": f"{schema}.owned"})
            assert connection.scalar(sa.text(f'SELECT version_num FROM "{schema}"."alembic_version"')) == first
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            connection.execute(sa.text(f'DROP TABLE IF EXISTS "public"."{probe_table}"'))
        engine.dispose()
        sys.modules.pop(module_name, None)
        _build_migration_plan.cache_clear()
