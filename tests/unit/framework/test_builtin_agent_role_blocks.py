"""Acceptance tests for the blocks-only prompt cutover.

Built-in agents no longer carry a free-text ``system_prompt`` column. Their
role text lives entirely in the Prompt Builder catalog: MainAgent via the
shared ``20-role`` block, and each sub-agent via its own registered
``<domain>_role`` block. These tests prove a normal agent resolves a complete
role purely from blocks in its default composition.
"""

from __future__ import annotations

import pytest

from framework.models.enums import ExecutionType
from framework.prompts import build_prompt
from framework.prompts.agent_blocks import get_agent_blocks
from framework.prompts.discovery import default_prompt_root, discover_prompts

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module", autouse=True)
def _register_framework_prompts() -> None:
    # Register framework static/dynamic blocks and the built-in agent role
    # blocks (registered at agent-module import time via ``static_block``).
    discover_prompts(default_prompt_root(), raise_on_failure=True)
    import agents.default_sub_agent  # noqa: F401
    import agents.emails_agent  # noqa: F401
    import agents.records_agent  # noqa: F401
    import agents.slack_agent  # noqa: F401


def test_main_agent_role_renders_from_the_shared_role_block() -> None:
    prompt = build_prompt(agent_name="MainAgent", role=ExecutionType.AGENT).prompt
    assert "<role>" in prompt
    assert "You operate within AgentFlow" in prompt
    assert "<context_model>" in prompt


@pytest.mark.parametrize(
    ("agent_name", "role_block", "role_text"),
    [
        ("SlackAgent", "slack_role", "focused Slack assistant"),
        ("RecordsAgent", "records_role", "precise records assistant"),
        ("EmailsAgent", "emails_role", "expert email assistant"),
        ("DefaultSubAgent", "default_sub_agent_role", "DefaultSubAgent"),
    ],
)
def test_builtin_sub_agent_role_leads_its_default_blocks_only_prompt(
    agent_name: str, role_block: str, role_text: str
) -> None:
    # The per-agent role block is selected first in that agent's default
    # composition (agent_instructions lane).
    default_blocks = get_agent_blocks(agent_name, role=ExecutionType.SUB_AGENT)
    assert default_blocks[0] == role_block

    prompt = build_prompt(agent_name=agent_name, role=ExecutionType.SUB_AGENT).prompt
    assert f"<{role_block}>" in prompt
    assert role_text in prompt
    assert "<context_model>" in prompt
