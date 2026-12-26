"""Run import proofs in new interpreters so pytest's registries cannot mask duplicate loads."""

from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]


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
    assert agents == discover_agent_implementations("agentflow_core.bundled.agents")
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

    before = register("agentflow_core")
    assert before[0]["probe"] is resolve and before[1] and "goal_reconciliation" in before[2]
    assert register("agentflow_core") == before


def _hello() -> None:
    from agentflow_core.extensions.api.testing import check_extension

    result = check_extension("hello_extension.extension")
    assert result.artifact_view("greeting_card").example_data["language"] == "French"


@pytest.mark.parametrize("case", ["agents", "hello", "cli", "guard"])
def test_core_imports(case: str, tmp_path: Path) -> None:
    example = ROOT / "examples/hello_extension"
    env = {
        "PYTHONPATH": os.pathsep.join(map(str, (ROOT, example))),
        "PYTHON_DOTENV_DISABLED": "1",
        "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        "AGENTFLOW_AGENT_PACKAGES": "agentflow_core.bundled.agents",
        "AGENTFLOW_TOOL_PACKAGES": "agentflow_core.bundled.tools",
        "AGENTFLOW_FIRST_PARTY_MODULES": "agentflow_core.first_party.brand",
    }
    args = ["-m", "tests.component.test_core_imports", case]
    if case == "cli":
        args = [
            "-m",
            "agentflow_core.extensions.check_imports",
            str(example / "hello_extension"),
            "--root",
            str(ROOT),
        ]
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
    if case == "hello":
        _hello()
    else:
        _registrations()
