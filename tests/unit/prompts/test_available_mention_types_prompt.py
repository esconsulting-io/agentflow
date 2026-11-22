"""Tests for the available_mention_types dynamic prompt block."""

from __future__ import annotations

import pytest

from config.settings import MAIN_AGENT_NAME
from framework.models.enums import ExecutionType
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.catalog import build_prompt_block_catalog

pytestmark = pytest.mark.unit


def test_registered_for_all_agents_and_listed_in_agent_catalog():
    reg = prompt_block_registry.get_block("available_mention_types")
    assert reg is not None
    assert reg.agents == []
    assert reg.category == "capabilities"
    assert reg.configurable is True
    assert reg.cache_scope == "tenant"
    assert reg.agent_cache_scope == "shared"

    catalog = build_prompt_block_catalog(agent_name=MAIN_AGENT_NAME, role=ExecutionType.AGENT)
    item = next(item for item in catalog if item.id == "available_mention_types")
    assert item.block_type == "dynamic"
    assert item.available is True
