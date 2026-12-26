"""The runnable example extension under ``examples/hello_extension`` converges into a real tenant database.

The catalog sync runs as a subprocess through ``scripts/sync_system_catalog.py`` with the example named in
``AGENTFLOW_EXTENSION_MODULES``, exactly as ``docs/guides/extensions/hello-example.mdx`` tells a reader to configure it.
"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from tests.fixtures.session_database import clone_migrated_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE_ROOT = _REPO_ROOT / "examples" / "hello_extension"
_HELLO_AGENT_ID = "ed477293-5999-46eb-b650-d900103c595d"
_MAIN_AGENT_ID = "314c9222-262c-4110-822f-f81e34b7859f"


@pytest_asyncio.fixture
async def migrated_tenant():
    tenant = f"hello-extension-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = False
    try:
        await clone_migrated_tenant(tenant)
        created = True
        yield tenant
    finally:
        if created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            cleanup = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            assert cleanup.database_dropped


def _sync_catalog_with_example(tenant: str, example_root: Path = _EXAMPLE_ROOT) -> None:
    env = {
        **os.environ,
        "TENANT": tenant,
        "PYTHONPATH": os.pathsep.join((str(_REPO_ROOT), str(example_root))),
        "AGENTFLOW_EXTENSION_MODULES": "hello_extension.extension",
    }
    completed = subprocess.run(
        [sys.executable, "scripts/sync_system_catalog.py"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout[-4000:] + completed.stderr[-4000:]
    assert "first registration wins" not in completed.stdout + completed.stderr


@pytest.mark.asyncio
async def test_example_extension_converges_agent_tool_prompt_and_skill(migrated_tenant: str) -> None:
    _sync_catalog_with_example(migrated_tenant)

    async with tenant_context(migrated_tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            agent = (
                await session.execute(
                    text("SELECT name, is_system_agent FROM agents WHERE id = :id"), {"id": _HELLO_AGENT_ID}
                )
            ).one()
            parents = (
                (
                    await session.execute(
                        text(
                            "SELECT parent_id::text FROM agent_subagents WHERE child_id = :id AND archived_at IS NULL"
                        ),
                        {"id": _HELLO_AGENT_ID},
                    )
                )
                .scalars()
                .all()
            )
            tools = (
                (
                    await session.execute(
                        text(
                            "SELECT t.name FROM agent_tools at JOIN tools t ON t.id = at.tool_id WHERE "
                            "at.agent_id = :id AND at.archived_at IS NULL"
                        ),
                        {"id": _HELLO_AGENT_ID},
                    )
                )
                .scalars()
                .all()
            )
            skills = (
                (
                    await session.execute(
                        text(
                            "SELECT s.name FROM agent_skills ag JOIN skills s ON s.id = ag.skill_id WHERE "
                            "ag.agent_id = :id AND ag.archived_at IS NULL"
                        ),
                        {"id": _HELLO_AGENT_ID},
                    )
                )
                .scalars()
                .all()
            )
            prompt_block_ids = (
                await session.execute(
                    text("SELECT block_ids FROM prompt_configs WHERE agent_id = :id AND user_id IS NULL"),
                    {"id": _HELLO_AGENT_ID},
                )
            ).scalar_one()

    assert tuple(agent) == ("HelloAgent", True)
    assert parents == [_MAIN_AGENT_ID]
    assert {"hello_greet", "pick_greeting", "load_skill", "retrieval"} <= set(tools)
    assert sorted(skills) == ["greeting-etiquette", "hello-greeting"]
    assert {"hello_role", "greeting_languages"} <= set(prompt_block_ids)


@pytest.mark.asyncio
async def test_packaged_view_refresh_preserves_disabled_type(migrated_tenant: str, tmp_path: Path) -> None:
    package = shutil.copytree(_EXAMPLE_ROOT / "hello_extension", tmp_path / "hello_extension")
    view = package / "content/artifacts/greeting_card/VIEW.a2mdx"
    query = text(
        "SELECT mdx_source, example_data, supports_streaming, available FROM artifacts WHERE name='greeting_card'"
    )
    sample = {"language": "French", "message": "Bonjour, Camille !"}
    async with tenant_context(migrated_tenant):
        db = await get_database()
        _sync_catalog_with_example(migrated_tenant, tmp_path)
        async with db.async_session_factory() as session:
            assert (await session.execute(query)).one() == (view.read_text(), sample, False, True)
            await session.execute(text("UPDATE artifacts SET available=false WHERE name='greeting_card'"))
            await session.commit()

        revised = '@surface revised\n@root\n<Text id="msg">{{/message}}</Text>'
        view.write_text(revised)
        _sync_catalog_with_example(migrated_tenant, tmp_path)
        async with db.async_session_factory() as session:
            assert (await session.execute(query)).one() == (revised, sample, False, False)
