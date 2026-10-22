from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write_prompt_extension(
    tmp_path: Path,
    *,
    module_name: str,
    extension_id: str,
    prompt_name: str,
) -> None:
    content_root = tmp_path / "content"
    prompt_root = content_root / "prompts" / "static" / prompt_name
    prompt_root.mkdir(parents=True)
    (prompt_root / "PROMPT.md").write_text(
        textwrap.dedent(
            f"""\
            ---
            agents:
            - MainAgent
            category: context
            description: {prompt_name} proof
            ---
            Extension content loaded after its descriptor.
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / f"{module_name}.py").write_text(
        textwrap.dedent(
            f"""\
            from pathlib import Path
            from framework.extensions import AgentFlowExtension

            extension = AgentFlowExtension(
                id={extension_id!r},
                version="1.0.0",
                content_root=Path({str(content_root)!r}),
            )
            """
        ),
        encoding="utf-8",
    )


def _run_startup_script(tmp_path: Path, *, module_name: str, script: str) -> None:
    environment = os.environ.copy()
    environment.update(
        {
            "AGENTFLOW_ALLOW_NO_DATABASE": "true",
            "AGENTFLOW_EXTENSION_MODULES": module_name,
            "AGENTFLOW_STRICT_DISCOVERY": "true",
            "PYTHONPATH": os.pathsep.join((str(tmp_path), environment.get("PYTHONPATH", ""))),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=30,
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

        async def no_op():
            return None

        async def start():
            application = Application()
            application._create_litellm_service = no_op
            application._load_application_tools = no_op
            application._validate_composed_registries = lambda registered: None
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


def test_startup_loads_extension_descriptors_before_prompt_discovery(tmp_path: Path) -> None:
    _write_prompt_extension(
        tmp_path,
        module_name="startup_order_extension",
        extension_id="startup-order",
        prompt_name="extension_startup_order",
    )
    script = textwrap.dedent(
        """\
        import asyncio
        import sys

        from framework.bootstrap.startup import Application

        assert "framework.prompts.blocks" not in sys.modules

        async def no_op():
            return None

        async def verify():
            application = Application()
            application._create_litellm_service = no_op
            application._load_application_tools = no_op
            application._validate_composed_registries = lambda registered: None
            application._startup_tenant_names = lambda: ()
            await application.startup()

            from framework.prompts.block_registry import prompt_block_registry

            assert prompt_block_registry.get_block("extension_startup_order") is not None

        asyncio.run(verify())
        """
    )
    _run_startup_script(tmp_path, module_name="startup_order_extension", script=script)


def test_startup_refreshes_extension_prompts_after_early_prompt_import(tmp_path: Path) -> None:
    _write_prompt_extension(
        tmp_path,
        module_name="lifespan_refresh_extension",
        extension_id="lifespan-refresh",
        prompt_name="extension_lifespan_refresh",
    )
    script = textwrap.dedent(
        """\
        import asyncio

        from framework.prompts.block_registry import prompt_block_registry

        assert prompt_block_registry.get_block("extension_lifespan_refresh") is None

        from framework.bootstrap.startup import Application

        async def no_op():
            return None

        async def verify():
            application = Application()
            application._create_litellm_service = no_op
            application._load_application_tools = no_op
            application._validate_composed_registries = lambda registered: None
            application._startup_tenant_names = lambda: ()
            await application.startup()
            assert prompt_block_registry.get_block("extension_lifespan_refresh") is not None

        asyncio.run(verify())
        """
    )
    _run_startup_script(tmp_path, module_name="lifespan_refresh_extension", script=script)


def test_startup_applies_extension_client_after_builtin_tool_imports(tmp_path: Path) -> None:
    (tmp_path / "client_owner_extension.py").write_text(
        textwrap.dedent(
            """\
            from framework.base_client import BaseClientSingleton
            from framework.extensions import AgentFlowExtension, register_extension_client

            class ExtensionClient(BaseClientSingleton[str]):
                def __init__(self):
                    super().__init__(str, name="shared_runtime")

                async def _initialize(self):
                    self._instance = "extension"
                    self._is_initialized = True

            extension_client = ExtensionClient()

            def register():
                register_extension_client("shared_runtime", extension_client)

            extension = AgentFlowExtension(id="client-owner", version="1.0.0", register=register)
            """
        ),
        encoding="utf-8",
    )
    script = textwrap.dedent(
        """\
        import asyncio

        from framework.base_client import BaseClientSingleton, get_client, register_client
        from framework.bootstrap.startup import Application

        class BuiltInClient(BaseClientSingleton[str]):
            def __init__(self):
                super().__init__(str, name="shared_runtime")

            async def _initialize(self):
                self._instance = "built-in"
                self._is_initialized = True

        async def no_op():
            return None

        async def load_tools():
            register_client("shared_runtime", BuiltInClient(), replace=True)
            assert await get_client("shared_runtime") == "built-in"

        async def verify():
            application = Application()
            application._create_litellm_service = no_op
            application._load_application_tools = load_tools
            application._validate_composed_registries = lambda registered: None
            application._startup_tenant_names = lambda: ()
            await application.startup()
            assert await get_client("shared_runtime") == "extension"

        asyncio.run(verify())
        """
    )
    _run_startup_script(tmp_path, module_name="client_owner_extension", script=script)
