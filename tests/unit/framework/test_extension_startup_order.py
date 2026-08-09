from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_startup_loads_extension_descriptors_before_prompt_discovery(tmp_path: Path) -> None:
    content_root = tmp_path / "content"
    prompt_root = content_root / "prompts" / "static" / "extension_startup_order"
    prompt_root.mkdir(parents=True)
    (prompt_root / "PROMPT.md").write_text(
        textwrap.dedent(
            """\
            ---
            agents:
            - MainAgent
            category: context
            description: extension startup order proof
            ---
            Extension content loaded after its descriptor.
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / "startup_order_extension.py").write_text(
        textwrap.dedent(
            f"""\
            from pathlib import Path
            from framework.extensions import AgentFlowExtension

            extension = AgentFlowExtension(
                id="startup-order",
                version="1.0.0",
                content_root=Path({str(content_root)!r}),
            )
            """
        ),
        encoding="utf-8",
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
    environment = os.environ.copy()
    environment.update(
        {
            "AGENTFLOW_ALLOW_NO_DATABASE": "true",
            "AGENTFLOW_EXTENSION_MODULES": "startup_order_extension",
            "AGENTFLOW_STRICT_DISCOVERY": "true",
            "PYTHONPATH": os.pathsep.join((str(tmp_path), environment.get("PYTHONPATH", ""))),
        }
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
