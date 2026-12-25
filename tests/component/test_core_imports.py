"""Run import proofs in new interpreters so pytest's registries cannot mask duplicate loads."""

from importlib import import_module
import os
from pathlib import Path
import pkgutil
import subprocess
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _identity(old_first: bool) -> None:
    # Exercise the disk bootstrap before importing even the alias table.
    if old_first:
        for package in ("agents", "connection_providers"):
            import_module(package)
    import agentflow_core
    from agentflow_core._legacy_names import old_name
    from agentflow_core.integrations.manifests import register_connection_provider
    from agentflow_core.tools.registry import tool_registry

    tools = []
    tool_registry.add_tool_registration_hook(tools.append)
    for item in pkgutil.walk_packages(agentflow_core.__path__, "agentflow_core."):
        new = item.name
        if new in {
            "agentflow_core.extensions.alembic.env",
            "agentflow_core.bundled",
            "agentflow_core._legacy_names",
            "agentflow_core._migration_imports",
        }:
            continue
        old = old_name(new)
        assert old != new
        first, second = (old, new) if old_first else (new, old)
        module = import_module(first)
        assert module is import_module(second), new
        assert module.__name__ == module.__spec__.name == new
        if old.startswith("connection_providers.") and old.endswith(".provider"):
            # Even the template tools require their manifest before decorators run.
            register_connection_provider(module.PROVIDER)

    keys = [(tool.func.__module__, tool.func.__qualname__) for tool in tools]
    assert keys and len(keys) == len(set(keys))
    for tool in tools:
        assert tool_registry.get_tool(tool.name) is tool
    for suffix in ("native_parser_worker", "workers.agent_jobs", "bootstrap.provisioning"):
        old, new = "framework." + suffix, "agentflow_core." + suffix
        first, second = (old, new) if old_first else (new, old)
        assert import_module(first) is import_module(second)
    package = Path(agentflow_core.__file__).parent
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if path and Path(path).resolve().is_relative_to(package):
            parts = Path(path).resolve().relative_to(package).with_suffix("").parts
            expected = ".".join(("agentflow_core", *parts)).removesuffix(".__init__")
            assert module.__name__ == expected, path


def _registrations() -> None:
    from agentflow_core.agents.discovery import discover_agent_implementations
    from agentflow_core.agents.implementations import AgentImplementations
    from agentflow_core.config.settings import AGENTFLOW_AGENT_PACKAGES, AGENTFLOW_TOOL_PACKAGES, settings

    assert AGENTFLOW_AGENT_PACKAGES == ["agentflow_core.bundled.agents"]
    assert AGENTFLOW_TOOL_PACKAGES == ["agentflow_core.bundled.tools"]
    assert settings.AGENTFLOW_FIRST_PARTY_MODULES == ("agentflow_core.first_party.brand",)
    AgentImplementations.ensure_implementations_registered()
    agents = AgentImplementations.list_implementations()
    assert "MainAgent" in agents
    assert (
        agents
        == discover_agent_implementations("agents")
        == discover_agent_implementations("agentflow_core.bundled.agents")
    )
    assert len(agents) == len(set(agents.values()))

    async def resolve(refs):
        return refs

    def register(root):
        import_module(root + ".context.entity_resolvers").register_entity_resolver("probe", resolve)
        import_module(root + ".workers.outbox_handlers").register_default_outbox_handlers()
        import_module(root + ".workers.scheduled_job_handlers").register_all_handlers()
        return (
            dict(import_module(root + ".context.entity_resolvers")._resolvers),
            import_module(root + ".outbox_service").get_registered_handlers(),
            dict(import_module(root + ".workers.scheduled_job_registry").job_handlers),
        )

    before = register("framework")
    assert before[0]["probe"] is resolve and before[1] and "goal_reconciliation" in before[2]
    assert register("agentflow_core") == before == register("framework")


def _patch() -> None:
    from agentflow_core._legacy_names import old_name

    with patch(old_name("agentflow_core.bundled.agents.tool_defaults") + ".get_system_agent_tool_defaults") as patched:
        assert import_module("agentflow_core.bundled.agents.tool_defaults").get_system_agent_tool_defaults is patched
    with patch(old_name("agentflow_core.agents.discovery") + ".register_agent_package") as patched:
        assert import_module("agentflow_core.agents.discovery").register_agent_package is patched


def _hello() -> None:
    from agentflow_core.extensions.api.testing import check_extension

    result = check_extension("hello_extension.extension")
    assert result.artifact_view("greeting_card").example_data["language"] == "French"


@pytest.mark.parametrize(
    "case", ["old", "new", "patch", "agents", "agentflow_core.bundled.agents", "hello", "cli", "legacy-module", "guard"]
)
def test_core_imports(case: str, tmp_path: Path) -> None:
    from agentflow_core._legacy_names import old_name

    example = ROOT / "examples/hello_extension"
    env = {
        "PYTHONPATH": os.pathsep.join(map(str, (ROOT, example))),
        "PYTHON_DOTENV_DISABLED": "1",
        "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        "AGENTFLOW_AGENT_PACKAGES": case if case.endswith("agents") else "agents",
        "AGENTFLOW_TOOL_PACKAGES": "tools,agentflow_core.bundled.tools",
        "AGENTFLOW_FIRST_PARTY_MODULES": "agentflow_core.first_party.brand",
    }
    args = ["-m", "tests.component.test_core_imports", case]
    if case == "cli":
        args = [
            "-m",
            old_name("agentflow_core.extensions.check_imports"),
            str(example / "hello_extension"),
            "--root",
            str(ROOT),
        ]
    elif case == "legacy-module":
        args = ["-m", old_name("agentflow_core.bundled.agents.main_agent")]
    elif case == "guard":
        env["PYTHONPATH"] += os.pathsep + str(ROOT / "agentflow_core")
        args = ["-c", "import agentflow_core"]
    result = subprocess.run([sys.executable, *args], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=120)
    if case == "guard":
        assert result.returncode == 1 and "ImportError: Remove the agentflow_core directory" in result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    case = sys.argv[1]
    if case in {"old", "new"}:
        _identity(case == "old")
    elif case == "hello":
        _hello()
    elif case == "patch":
        _patch()
    else:
        _registrations()
