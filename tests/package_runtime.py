"""Verify installed-wheel runtime or the existing source runtime with --source."""

import argparse
import asyncio
import json
from logging.config import dictConfig
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from alembic.config import Config
from alembic.script import ScriptDirectory

import agentflow_core
from agentflow_core._migration_imports import migration_imports
from agentflow_core.bootstrap.startup import get_application
import agentflow_core.config as config
from agentflow_core.evals.dispatcher import _load_environment
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.extensions.api.testing import check_extension
from agentflow_core.extensions.migrations import build_migration_plan
from agentflow_core.skills.defaults import load_skill_defaults
from agentflow_core.tools.sandbox.python_runner import python_runner_sources
from agentflow_core.tools.sandbox.sugarbun_sdk import agentflow_sandbox_sdk_module_source


async def verify(*, source: bool) -> None:
    installed_root = Path(agentflow_core.__file__).resolve().parent.parent
    if source:
        assert installed_root == Path.cwd().resolve(), "Core must load from the source checkout"
    else:
        assert installed_root.is_relative_to(Path(sys.prefix).resolve()), "Core must load from the installed wheel"
        assert not (Path.cwd() / "agentflow_core").exists(), "Run outside the core checkout"
    dictConfig(json.loads((Path(config.__file__).parent / "uvicorn_logging.json").read_text()))

    plan = build_migration_plan([])
    assert tuple(target.target_id for target in plan.targets) == ("core",)
    assert plan.targets[0].head in plan.targets[0].known_revisions
    if source:
        with migration_imports():
            source_migrations = ScriptDirectory.from_config(Config(str(installed_root / "alembic.ini")))
            assert source_migrations.get_heads() == [plan.targets[0].head]
    skills = {skill.name: skill for skill in load_skill_defaults()}
    assert skills["brand"].is_templated, "The installed brand skill must retain its Jinja template"
    assert "html-template-registry" in skills
    assert {"references/frontend-design.md", "references/frontend-design-license.md"} <= set(
        skills["html-canvas"].files
    ), "The html-canvas skill must ship its vendored frontend-design guidance and license"
    assert eval_environment_registry.names() == ("demo", "generic", "tool_selection")
    for name in eval_environment_registry.names():
        assert _load_environment(name).eval_environment == name
        for dataset in eval_environment_registry.require(name).datasets:
            scenarios = json.loads(dataset.scenario_file.read_text())
            assert isinstance(scenarios, list) and scenarios, f"The installed {dataset.id} must contain scenarios"

    assert "sugarbun.hostCall" in agentflow_sandbox_sdk_module_source(), "The sandbox SDK must ship with the wheel"
    assert all(path.is_file() for path in python_runner_sources()), "The Python runner must ship with the wheel"

    if not source:
        # Release and preview builds run a standalone copy of this script without the examples tree.
        with TemporaryDirectory() as directory:
            (Path(directory) / "wheel_probe.py").write_text("""
from agentflow_core.extensions import AgentFlowExtension, SettingsField, SettingsSection, register_settings_section

def register():
    register_settings_section(SettingsSection("probe", "Probe", (SettingsField("title", "Title", "text"),)))

extension = AgentFlowExtension("wheel-probe", "1.0.0", register=register)
""")
            sys.path.insert(0, directory)
            try:
                result = check_extension("wheel_probe")
                assert result.settings_section("probe").fields[0].name == "title"
            finally:
                sys.path.pop(0)

    await get_application()
    from agentflow_core.bundled.agents import AgentFactory
    from agentflow_core.prompts.block_registry import prompt_block_registry
    from agentflow_core.tools.registry import tool_registry

    assert "MainAgent" in AgentFactory.list_implementations()
    assert tool_registry.get_tool("load_skill") is not None
    assert prompt_block_registry.get_block("company_context") is not None
    from agentflow_core.main import app

    assert app.title == "AgentFlow API"
    command = (
        [sys.executable, "-m", "uvicorn", "agentflow_core.main:app", "--help"]
        if source
        else [str(Path(sys.executable).with_name("agentflow-serve")), "--help"]
    )
    subprocess.run(command, check=True)
    runtime = "Source checkout" if source else "Installed wheel"
    print(f"{runtime}: application, migrations, templates, logging, sandbox assets and CLI verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="store_true", help="Verify the existing source-checkout runtime")
    asyncio.run(verify(source=parser.parse_args().source))
