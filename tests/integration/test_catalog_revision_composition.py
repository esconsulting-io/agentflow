"""The maintenance sync and the server must fingerprint the same composition."""

import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

_REPO = Path(__file__).resolve().parents[2]
_SERVER_REVISION = """
import asyncio

from framework.bootstrap.startup import Application


async def main():
    app = Application()
    try:
        await app.startup()
        from framework.bootstrap.catalog_readiness import catalog_revision
        from framework.extensions import extension_registry

        print("REVISION", catalog_revision(), ",".join(loaded.descriptor.id for loaded in extension_registry.list()))
    finally:
        await app.shutdown()


asyncio.run(main())
"""
_PROVISION_TENANT = """
import asyncio
import os

from framework.database.tenant_provisioning import TenantProvisioner


async def main():
    from framework.database.connection import close_database
    from framework.utils.redis_pool import close_shared_redis
    from framework.utils.shared_cache import close_shared_cache_clients

    try:
        result = await TenantProvisioner().provision_tenant(os.environ["TENANT"], provision_s3_bucket=False)
        assert result["database_created"] is True
        assert result["migrations_run"] is True
        assert result["data_seeded"] is True
        assert result["errors"] == []
        from framework.bootstrap.catalog_readiness import catalog_revision
        from framework.extensions import extension_registry

        print("REVISION", catalog_revision(), ",".join(loaded.descriptor.id for loaded in extension_registry.list()))
    finally:
        await close_database()
        await close_shared_redis()
        await close_shared_cache_clients()


asyncio.run(main())
"""
_EXTENSION = """
from pathlib import Path

from framework.extensions.contracts import AgentFlowExtension


def _register():
    return None


extension = AgentFlowExtension(
    id="revision-probe", version="1.0.0", register=_register,
    content_root=Path(__file__).with_name("probe_content"),
)
"""


def _run(command: list[str], env: dict[str, str]) -> str:
    # Fresh interpreters: registry state must not leak between the two entrypoints.
    completed = subprocess.run(command, cwd=_REPO, env=env, capture_output=True, text=True, timeout=180, check=False)
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]
    return completed.stdout


def test_fresh_provisioning_and_sync_select_the_revision_a_server_with_extensions_serves(tmp_path, requires_database):
    """A separately provisioned tenant must boot; warm test-process registries cannot hide a bad fingerprint."""
    (tmp_path / "revision_probe_extension.py").write_text(_EXTENSION)
    skill = tmp_path / "probe_content" / "skills" / "revision-probe" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: revision-probe\ndescription: Catalog composition probe\n---\nSynthetic test content.\n"
    )
    tenant = f"catalog-composition-{uuid4().hex[:12]}"
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"TENANT", "PREWARM_TENANTS", "AGENTFLOW_EXTENSION_MODULES", "AGENTFLOW_CONTROL_DATABASE_URL"}
        and not name.startswith(("AURORA_", "POSTGRES_"))
    }
    env.update(
        ENVIRONMENT="development",
        DATABASE_URL=requires_database,
        TENANT=tenant,
        AGENTFLOW_ALLOW_NO_DATABASE="false",
        AGENTFLOW_EXTENSION_MODULES="revision_probe_extension",
        PYTHONPATH=os.pathsep.join([str(_REPO), str(tmp_path)]),
    )

    try:
        provisioned = next(
            line
            for line in _run([sys.executable, "-c", _PROVISION_TENANT], env).splitlines()
            if line.startswith("REVISION")
        ).split()
        server = next(
            line
            for line in _run([sys.executable, "-c", _SERVER_REVISION], env).splitlines()
            if line.startswith("REVISION")
        ).split()
        script_revision = _run([sys.executable, "scripts/sync_system_catalog.py", "--print-revision"], env).split()[-1]

        assert provisioned[2] == server[2] == "revision-probe"
        assert provisioned[1] == script_revision == server[1]
    finally:
        _run(
            [sys.executable, "-m", "framework.database.tenant_provisioning", tenant, "--drop", "--force", "--no-s3"],
            env,
        )
