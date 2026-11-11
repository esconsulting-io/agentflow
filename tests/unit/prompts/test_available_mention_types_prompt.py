"""Tests for the available_mention_types dynamic prompt block."""

from __future__ import annotations

from contextlib import asynccontextmanager
import sys
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import MAIN_AGENT_NAME
from framework.models.enums import ExecutionType
from framework.prompts.block_registry import SkipPromptBlockCache, prompt_block_registry
from framework.prompts.catalog import build_prompt_block_catalog

available_mention_types_prompt = sys.modules[
    prompt_block_registry.get_block("available_mention_types").builder.__module__
]

pytestmark = pytest.mark.unit


class _FakeDb:
    """Tenant DB stub with no custom mention types and no availability overrides."""

    def __init__(self):
        self.checkouts = 0
        self.session = object()
        self.active = False

    @asynccontextmanager
    async def async_session_factory(self):
        self.checkouts += 1
        self.active = True
        try:
            yield self.session
        finally:
            self.active = False

    async def list_db_mention_types(self, *, session=None):
        assert self.active and session is self.session
        return []

    async def list_db_mention_type_availability(self, *, session=None):
        assert self.active and session is self.session
        return {}


async def test_renders_core_mention_types_from_framework_registry():
    db = _FakeDb()
    with patch.object(available_mention_types_prompt, "get_database", AsyncMock(return_value=db)):
        rendered = await available_mention_types_prompt.render()
    assert db.checkouts == 1
    assert not db.active

    assert rendered.startswith("<available_mention_types>")
    assert rendered.endswith("</available_mention_types>")
    assert "Closed catalog of mention types registered for this workspace." in rendered
    assert '<type key="knowledge_base" label="Knowledge base" />' in rendered
    assert '<type key="file" label="File" />' in rendered


async def test_skips_cache_when_db_unavailable():
    with (
        patch.object(available_mention_types_prompt, "get_database", AsyncMock(side_effect=RuntimeError("no db"))),
        pytest.raises(SkipPromptBlockCache),
    ):
        await available_mention_types_prompt.render()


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
