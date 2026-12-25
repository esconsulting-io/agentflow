"""Acceptance tests for the blocks-only prompt cutover.

Built-in agents no longer carry a free-text ``system_prompt`` column. Their
role text lives entirely in the Prompt Builder catalog: MainAgent via the
shared ``20-role`` block, and each sub-agent via its own registered
``<domain>_role`` block. These tests prove a normal agent resolves a complete
role purely from blocks in its default composition.
"""

from __future__ import annotations

import pytest

from agentflow_core.content_paths import builtin_prompt_root
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.prompts import build_prompt
from agentflow_core.prompts.agent_blocks import get_agent_blocks
from agentflow_core.prompts.discovery import default_prompt_root, discover_prompts


@pytest.fixture(scope="module", autouse=True)
def _register_framework_prompts() -> None:
    # Register framework static/dynamic blocks and the built-in agent role
    # blocks (registered at agent-module import time via ``static_block``).
    discover_prompts(builtin_prompt_root(), raise_on_failure=True)
    discover_prompts(default_prompt_root(), raise_on_failure=True)
    import agentflow_core.bundled.agents.default_sub_agent  # noqa: F401
    import agentflow_core.bundled.agents.slack_agent  # noqa: F401


@pytest.mark.parametrize(
    ("agent_name", "role_block", "role_text"),
    [
        ("SlackAgent", "slack_role", "You are the user's Slack assistant"),
        ("DefaultSubAgent", "default_sub_agent_role", "DefaultSubAgent"),
    ],
)
def test_builtin_sub_agent_role_renders_in_its_default_blocks_only_prompt(
    agent_name: str, role_block: str, role_text: str
) -> None:
    # The per-agent role block is part of that agent's default composition.
    # The shared human-facing blocks (soul first, order 10) are all-agents now,
    # so they precede the per-agent role block; the runtime suppresses them at
    # DELEGATED invocation position.
    default_blocks = get_agent_blocks(agent_name, role=ExecutionType.SUB_AGENT)
    assert default_blocks[0] == "soul"
    assert role_block in default_blocks

    prompt = build_prompt(agent_name=agent_name, role=ExecutionType.SUB_AGENT).prompt
    assert f"<{role_block}>" in prompt
    assert role_text in prompt
