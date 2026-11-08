"""Verify installed-wheel runtime or the existing source runtime with --source."""

import argparse
import asyncio
import json
from logging.config import dictConfig
from pathlib import Path
import subprocess
import sys
import tempfile

from alembic.config import Config
from alembic.script import ScriptDirectory

import config
import framework
from framework.bootstrap.startup import get_application
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import eval_environment_registry
from framework.extensions.migrations import build_migration_plan
from framework.skills.defaults import load_skill_defaults
from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.deno_argv import resolve_runner_entry


async def verify(*, source: bool) -> None:
    installed_root = Path(framework.__file__).resolve().parent.parent
    if source:
        assert installed_root == Path.cwd().resolve(), "Core must load from the source checkout"
    else:
        assert installed_root.is_relative_to(Path(sys.prefix).resolve()), "Core must load from the installed wheel"
        assert not (Path.cwd() / "framework").exists(), "Run outside the core checkout"
    dictConfig(json.loads((Path(config.__file__).parent / "uvicorn_logging.json").read_text()))

    plan = build_migration_plan([])
    assert tuple(target.target_id for target in plan.targets) == ("core",)
    assert plan.targets[0].head in plan.targets[0].known_revisions
    if source:
        source_migrations = ScriptDirectory.from_config(Config(str(installed_root / "alembic.ini")))
        assert source_migrations.get_heads() == [plan.targets[0].head]
    skills = {skill.name: skill for skill in load_skill_defaults()}
    assert skills["brand"].is_templated, "The installed brand skill must retain its Jinja template"
    assert "html-template-registry" in skills
    register_builtin_eval_environments()
    assert eval_environment_registry.names() == ("core", "demo", "misdirection")

    with tempfile.TemporaryDirectory() as directory:
        materialize_sandbox_bundle(bundle_dir=directory, source="export function ping() { return 'ok'; }")
        assert (Path(directory) / "agentflow_sandbox" / "mod.ts").is_file()
    assert Path(resolve_runner_entry()).is_file(), "Sandbox runner must ship with the wheel"
    frontend_design = installed_root / "framework" / "artifacts" / "vendor" / "frontend_design"
    for vendored in ("frontend-design.md", "NOTICE.md", "LICENSE.txt"):
        assert (frontend_design / vendored).is_file(), f"Vendored frontend-design {vendored} must ship with the wheel"

    await get_application()
    from agents import AgentFactory
    from framework.prompts.block_registry import prompt_block_registry
    from framework.registry import tool_registry

    assert "MainAgent" in AgentFactory.list_implementations()
    assert tool_registry.get_tool("load_skill") is not None
    assert prompt_block_registry.get_block("company_context") is not None
    from main import app

    assert app.title == "AgentFlow API"
    command = (
        [sys.executable, "-m", "uvicorn", "main:app", "--help"]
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
