"""A fresh ASGI process can compose the default installation or independent extension content.

The default installation starts a cold interpreter. The others start from a process that has imported only third-party
packages (``tests/fixtures/fast_child.py``): every AgentFlow module is still imported by the child itself, which is what
they are about.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest

from tests.fixtures.fast_child import create_fast_child, run_fast_child

pytestmark = pytest.mark.integration

_EXTENSION = """from pathlib import Path
import os
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.decorators import agent
from agentflow_core.extensions import AgentFlowExtension
from agentflow_core.extensions.contributions import register_agent_tool_defaults
@agent(name="CompositionAgent", description="Descriptor-owned agent", icon="artificial-intelligence")
class CompositionAgent(Agent): pass
def register():
    if os.environ['COMPOSITION_MODE'] == 'descriptor':
        import composition_tools
    AgentFactory.register_implementation('CompositionAgent', CompositionAgent)
    register_agent_tool_defaults('CompositionAgent', {'composition_probe'})
extension = AgentFlowExtension(id='composition-probe', version='1.0.0', register=register,
    content_root=Path(__file__).parent / 'content')
"""

_PROBE = """import importlib.abc
import json
import os
import sys
mode = os.environ['COMPOSITION_MODE']
blocked = []
if mode != 'default':
    class NoBundled(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            content = {'agents', 'tools', 'artifacts', 'prompts', 'migrations'}
            bundled = fullname.startswith(('agentflow_core.bundled.', 'agentflow_core.migrations'))
            if bundled or fullname.split('.')[0] in content:
                blocked.append(fullname)
                raise AssertionError(f'Forbidden bundled content import: {fullname}')
    sys.meta_path.insert(0, NoBundled())
from agentflow_core.app.asgi import app
from agentflow_core.llm import http_client
# Provider TLS warmup is external I/O, separate from local composition and request serving.
http_client.PROVIDER_BASE_URLS.clear()
from starlette.testclient import TestClient
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.tools.registry import tool_registry
from tests.fixtures.fast_child import report_ready
report_ready()
with TestClient(app) as client:
    assert app.state.application.is_initialized()
    health = client.get('/health')
    assert health.status_code == 200 and health.json() == {'status': 'healthy'}
    ready = client.get('/ready')
    assert ready.status_code == 503
    assert ready.json() == {'ready': False, 'reason': 'database not configured'}
    if mode == 'default':
        assert AgentFactory.is_registered('MainAgent')
        assert AgentFactory.agent_access('ResourceAuthorAgent') == 'agent_authors'
        assert 'read_artifact' in extension_contribution_registry.agent_tool_defaults()['MainAgent']
        assert tool_registry.get_tool('read_artifact') is not None
        assert prompt_block_registry.get_block('evaluation_judge_role') is not None
    else:
        assert list(AgentFactory.list_implementations()) == ['CompositionAgent']
        from agentflow_core.tool_catalog import BASELINE_TOOL_LABELS
        expected = set(BASELINE_TOOL_LABELS) | {'composition_probe'}
        assert {tool.name for tool in tool_registry.list_all_tools()} == expected
        assert prompt_block_registry.get_block('composition_role').agents == ['CompositionAgent']
        if mode == 'packages':
            assert prompt_block_registry.get_block('communication').content == 'Base-owned communication.'
        assert extension_contribution_registry.agent_tool_defaults() == {
            'CompositionAgent': frozenset({'composition_probe'})}
assert blocked == [], blocked  # Includes imports attempted and swallowed during shutdown.
print(json.dumps({'mode': mode, 'initialized': True, 'health': 200, 'ready': 503, 'bundled_imports': len(blocked)}))
"""


def _composition_environment(tmp_path: Path, mode: str) -> dict[str, str]:
    root = Path(__file__).resolve().parents[2]
    prompt = tmp_path / "content/prompts/static/composition_role/PROMPT.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text(
        "---\ndescription: Descriptor composition role\nagents: [CompositionAgent]\n---\n"
        "Use the descriptor-owned composition tool.\n"
    )
    (tmp_path / "composition_extension.py").write_text(_EXTENSION)
    (tmp_path / "composition_tools.py").write_text(
        "from agentflow_core.decorators import tool\n"
        "@tool(name='composition_probe', description='Read composition', cache='never')\n"
        "def composition_probe() -> dict[str, str]:\n"
        "    return {'source': 'descriptor'}\n"
    )
    environment = {
        **os.environ,
        "COMPOSITION_MODE": mode,
        "REDIS_URL": os.environ["BUDGET_TEST_REDIS_URL"],
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(root)]),
        "PYTHON_DOTENV_DISABLED": "1",
        "ENVIRONMENT": "test",
        "LOCAL_DEVELOPMENT": "true",
        "AGENTFLOW_ALLOW_NO_DATABASE": "true",
        "WORKER_MODE": "web",
        "CUSTOMER_TOOLKITS_ENABLED": "false",
        "AGENT_MCP_SERVER_ENABLED": "false",
        "DD_LLMOBS_ENABLED": "false",
        "AGENTFLOW_EXTENSION_MODULES": "" if mode == "default" else "composition_extension",
    }
    for name in (
        "DATABASE_URL",
        "AURORA_ENDPOINT",
        "AURORA_USERNAME",
        "AURORA_PASSWORD",
        "TENANT",
        "PREWARM_TENANTS",
        "AGENTFLOW_AGENT_PACKAGES",
        "AGENTFLOW_TOOL_PACKAGES",
        "AGENTFLOW_DEFAULT_CONTENT_ENABLED",
        "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED",
        "AGENTFLOW_FIRST_PARTY_MODULES",
        "AGENTFLOW_BASE_CONTENT_PATHS",
    ):
        environment.pop(name, None)
    if mode != "default":
        environment.update(
            AGENTFLOW_AGENT_PACKAGES="",
            AGENTFLOW_FIRST_PARTY_MODULES="",
            AGENTFLOW_TOOL_PACKAGES="composition_tools" if mode == "packages" else "",
            AGENTFLOW_DEFAULT_CONTENT_ENABLED="false",
            AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED="false",
        )
    if mode == "packages":
        base = tmp_path / "base/prompts/static/communication/PROMPT.md"
        base.parent.mkdir(parents=True)
        base.write_text(
            "---\ncategory: core\ndescription: Base communication override\norder: 40\n---\nBase-owned communication.\n"
        )
        environment["AGENTFLOW_BASE_CONTENT_PATHS"] = str(tmp_path / "base")
    return environment


@pytest.mark.parametrize("mode", ["default", "descriptor", "packages"])
async def test_asgi_lifespan_composes_owned_content_without_implicit_bundled_dependencies(
    tmp_path: Path, mode: str
) -> None:
    root = Path(__file__).resolve().parents[2]
    environment = _composition_environment(tmp_path, mode)
    process = await create_fast_child(
        "-c",
        _PROBE,
        warm=False,
        cold=mode == "default",
        reports_ready=True,
        cwd=root,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 45)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, output.decode()
    assert json.loads(output.splitlines()[-1]) == {
        "mode": mode,
        "initialized": True,
        "health": 200,
        "ready": 503,
        "bundled_imports": 0,
    }


_TENANT_PROBE = (
    _PROBE[: _PROBE.index("from agentflow_core.app.asgi import app")]
    + r"""
import asyncio
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.connection import close_database, get_database, tenant_context
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.tool_catalog import BASELINE_TOOL_LABELS

async def run():
    try:
        async with tenant_context(os.environ['COMPOSITION_TENANT']):
            db = await get_database()
            await bootstrap_tenant(db)
            config = await AgentDefinitionStore(db).get_agent_by_name('CompositionAgent')
            assert config is not None
            loaded = await AgentFactory.create_from_db(config.id)
            assert loaded.name == 'CompositionAgent'
            expected = set(BASELINE_TOOL_LABELS) | {'composition_probe'}
            assert {tool.name for tool in loaded.get_tools()} == expected
            assignments = await get_active_agent_tool_assignments(db, [config.id])
            assert set(assignments[config.id].tool_names) == expected
            async with db.async_session_factory() as session:
                from sqlalchemy import text
                sources = (await session.execute(text(
                    'SELECT t.name, t.source, a.assignment_source FROM agent_tools a '
                    'JOIN tools t ON t.id = a.tool_id WHERE a.agent_id = :agent_id AND a.archived_at IS NULL'
                ), {'agent_id': config.id})).all()
                assert {tuple(row) for row in sources} == {
                    (name, 'system', 'system_default') for name in expected}
    finally:
        await close_database()
asyncio.run(run())
assert blocked == [], blocked
print(json.dumps({'tenant': 'bootstrapped', 'agent': 'CompositionAgent', 'bundled_imports': 0}))
"""
)


async def test_descriptor_only_tenant_bootstraps_and_loads_real_required_tools(
    owned_tenant: str, tmp_path: Path
) -> None:
    from agentflow_core.tenant_discovery import build_tenant_database_url

    root = Path(__file__).resolve().parents[2]
    environment = _composition_environment(tmp_path, "descriptor")
    environment.update(DATABASE_URL=build_tenant_database_url(owned_tenant), COMPOSITION_TENANT=owned_tenant)
    process = await asyncio.to_thread(
        run_fast_child, "-c", _TENANT_PROBE, warm=False, cwd=root, env=environment, timeout=45
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert json.loads(process.stdout.splitlines()[-1]) == {
        "tenant": "bootstrapped",
        "agent": "CompositionAgent",
        "bundled_imports": 0,
    }
