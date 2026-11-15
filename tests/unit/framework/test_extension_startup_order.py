from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import litellm
import pytest

from config import settings as config_settings
from framework.bootstrap.startup import Application
from framework.extensions.contributions import extension_contribution_registry
from framework.extensions.registry import extension_registry
from framework.llm import http_client
from framework.llm.litellm_service import close_litellm_request_cache
from framework.plugins.registry import plugin_registry
from framework.prompts.block_registry import prompt_block_registry
import framework.prompts.blocks  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_MODULE_NAME = "startup_prompt_refresh_extension"
_PROMPT_NAME = "extension_startup_prompt_refresh"


@pytest.mark.asyncio
async def test_startup_registers_extension_prompts_after_prompt_discovery_already_ran(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASGI endpoint imports run prompt discovery before the lifespan registers extensions.

    Startup must still register the extension's prompt blocks; otherwise every agent that
    references them renders with unavailable blocks.
    """
    content_root = tmp_path / "content"
    prompt_root = content_root / "prompts" / "static" / _PROMPT_NAME
    prompt_root.mkdir(parents=True)
    (prompt_root / "PROMPT.md").write_text(
        textwrap.dedent(
            f"""\
            ---
            agents:
            - MainAgent
            category: context
            description: {_PROMPT_NAME} proof
            ---
            Extension content loaded after its descriptor.
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / f"{_MODULE_NAME}.py").write_text(
        textwrap.dedent(
            f"""\
            from pathlib import Path
            from framework.extensions import AgentFlowExtension

            extension = AgentFlowExtension(
                id="startup-prompt-refresh",
                version="1.0.0",
                content_root=Path({str(content_root)!r}),
            )
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(config_settings, "AGENTFLOW_EXTENSION_MODULES", [_MODULE_NAME])
    monkeypatch.setattr("framework.bootstrap.startup.AGENTFLOW_ALLOW_NO_DATABASE", True)
    monkeypatch.delenv("PREWARM_TENANTS", raising=False)
    monkeypatch.delenv("TENANT", raising=False)

    # The module-level prompt import above already ran prompt discovery, as the
    # ASGI app's endpoint imports do before the lifespan registers extensions.
    assert prompt_block_registry.get_block(_PROMPT_NAME) is None

    extensions_snapshot = extension_registry.snapshot()
    contributions_snapshot = extension_contribution_registry.snapshot()
    providers_snapshot = plugin_registry.snapshot()
    # Restoring drops any composition an earlier test remembered for another configuration.
    extension_registry.restore(extensions_snapshot)
    shared_http_client_before = http_client._shared_client
    request_cache_before = litellm.cache
    application = Application()
    try:
        await application.startup()

        block = prompt_block_registry.get_block(_PROMPT_NAME)
        assert block is not None
        assert block.agents == ["MainAgent"]
        assert block.content == "Extension content loaded after its descriptor."
    finally:
        # Tear down what the lifespan would, but only the LiteLLM process clients this
        # startup installed; ones another test installed earlier stay as they were.
        await application.shutdown()
        if shared_http_client_before is None:
            await http_client.close_shared_http_client()
        if request_cache_before is None:
            await close_litellm_request_cache()
        # Built-in content the real startup imported stays registered, matching its
        # cached modules; only the extension's own block is withdrawn.
        prompt_block_registry._blocks.pop(_PROMPT_NAME, None)
        extension_contribution_registry.restore(contributions_snapshot)
        extension_registry.restore(extensions_snapshot)
        plugin_registry.restore(providers_snapshot)
        sys.modules.pop(_MODULE_NAME, None)


def _run_startup_script(tmp_path: Path, *, module_name: str, script: str) -> None:
    environment = os.environ.copy()
    environment.update(
        {
            "AGENTFLOW_ALLOW_NO_DATABASE": "true",
            "AGENTFLOW_EXTENSION_MODULES": module_name,
            "PYTHONPATH": os.pathsep.join((str(tmp_path), environment.get("PYTHONPATH", ""))),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_zero_extension_catalog_exposes_main_agent_authoring_without_a_dedicated_agent(tmp_path: Path) -> None:
    _run_startup_script(
        tmp_path,
        module_name="",
        script="""
        import asyncio

        from framework.bootstrap.startup import Application
        from framework.agents.agent_factory import AgentFactory
        from framework.skills.defaults import load_skill_defaults
        from framework.artifacts.defaults import load_artifact_defaults
        from framework.prompts.block_registry import prompt_block_registry

        async def start():
            import framework.bootstrap.startup as startup

            startup.validate_composition = lambda registered: None
            application = Application()
            application._create_litellm_service = lambda: None
            application._load_code_definitions = lambda: None
            application._startup_tenant_names = lambda: ()
            await application.startup()

        asyncio.run(start())
        assert "ResourceAuthorAgent" not in AgentFactory.list_implementations()
        assert prompt_block_registry.get_block("resource_author_role") is None
        for defaults, names in (
            (load_skill_defaults(), {"skill-authoring", "tool-authoring", "artifact-authoring"}),
            (load_artifact_defaults(), {"draft_skill", "draft_tool", "draft_artifact_renderer"}),
        ):
            selected = {default.name: default for default in defaults if default.name in names}
            assert set(selected) == names
            assert all("MainAgent" in default.default_agents for default in selected.values())
        """,
    )
