from __future__ import annotations

import pytest

import framework.prompts  # noqa: F401 - trigger prompt block discovery
from framework.prompts.block_registry import prompt_block_registry

pytestmark = pytest.mark.unit


def test_safe_dynamic_blocks_share_cache_across_agents() -> None:
    for block_name in ("tasks_overview", "crm_context", "available_wiki"):
        reg = prompt_block_registry.get_block(block_name)
        assert reg is not None
        assert reg.agent_cache_scope == "shared"


def test_agent_specific_dynamic_blocks_keep_agent_scoped_cache() -> None:
    for block_name in ("available_artifacts", "available_skills", "available_knowledge_bases", "user_memory"):
        reg = prompt_block_registry.get_block(block_name)
        assert reg is not None
        assert reg.agent_cache_scope == "agent"
