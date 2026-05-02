from __future__ import annotations

from typing import Any

import pytest

from framework.context.tool_context import clear_context, set_full_context
from framework.prompts import db_blocks
from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry, prompt_block_is_preloadable

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_tool_context():
    clear_context()
    yield
    clear_context()


def _builder(name: str):
    async def _render() -> str:
        return f"{name} body"

    return _render


def test_prompt_block_is_preloadable_only_for_cached_conversation_dynamic_blocks():
    assert prompt_block_is_preloadable(
        PromptBlockRegistration(name="cached_context", builder=_builder("cached_context"))
    )
    assert not prompt_block_is_preloadable(
        PromptBlockRegistration(name="turn_context", builder=_builder("turn_context"), scope="turn")
    )
    assert not prompt_block_is_preloadable(
        PromptBlockRegistration(name="realtime_context", builder=_builder("realtime_context"), mode="real_time")
    )
    assert not prompt_block_is_preloadable(
        PromptBlockRegistration(name="no_cache_context", builder=_builder("no_cache_context"), no_cache=True)
    )
    assert not prompt_block_is_preloadable(PromptBlockRegistration(name="static_context", content="static body"))


def test_prompt_block_is_preloadable_respects_dynamic_metadata_override():
    reg = PromptBlockRegistration(name="overridden_context", builder=_builder("overridden_context"))

    assert not prompt_block_is_preloadable(reg, {"enabled": False})
    assert not prompt_block_is_preloadable(reg, {"mode": "real_time"})
    assert not prompt_block_is_preloadable(reg, {"scope": "turn"})

    turn_reg = PromptBlockRegistration(name="turn_context", builder=_builder("turn_context"), scope="turn")
    assert prompt_block_is_preloadable(turn_reg, {"scope": "conversation", "mode": "cached"})


@pytest.mark.asyncio
async def test_build_registered_prompt_blocks_preload_only_builds_preloadable_blocks(monkeypatch):
    registry = PromptBlockRegistry()
    set_full_context(bearer_token=None, tenant_id="tenant-a", user_id="user-1")

    calls: list[str] = []

    def _tracking_builder(name: str):
        async def _render() -> str:
            calls.append(name)
            return f"{name} body"

        return _render

    registry._register(
        PromptBlockRegistration(name="cached_context", agents=["Agent"], builder=_tracking_builder("cached_context"))
    )
    registry._register(
        PromptBlockRegistration(
            name="turn_context", agents=["Agent"], builder=_tracking_builder("turn_context"), scope="turn"
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="realtime_context",
            agents=["Agent"],
            builder=_tracking_builder("realtime_context"),
            mode="real_time",
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="no_cache_context",
            agents=["Agent"],
            builder=_tracking_builder("no_cache_context"),
            no_cache=True,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="override_realtime",
            agents=["Agent"],
            builder=_tracking_builder("override_realtime"),
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="override_cached",
            agents=["Agent"],
            builder=_tracking_builder("override_cached"),
            scope="turn",
        )
    )

    async def _load_db_prompt_blocks(_agent_name: str, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        assert include_disabled is True
        return [
            {
                "name": "override_realtime",
                "type": "dynamic",
                "mode": "real_time",
                "scope": "conversation",
                "enabled": True,
            },
            {
                "name": "override_cached",
                "type": "dynamic",
                "mode": "cached",
                "scope": "conversation",
                "enabled": True,
            },
        ]

    monkeypatch.setattr(db_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)

    context_blocks, db_rows = await db_blocks.build_registered_prompt_blocks(
        "Agent",
        registry=registry,
        preload_only=True,
    )

    assert calls == ["cached_context", "override_cached"]
    assert list(context_blocks) == ["cached_context", "override_cached"]
    assert len(db_rows) == 2


@pytest.mark.asyncio
async def test_build_registered_prompt_blocks_preload_only_noops_when_nothing_is_preloadable(monkeypatch):
    registry = PromptBlockRegistry()

    async def _unexpected_builder() -> str:
        raise AssertionError("preload_only should not build real-time blocks")

    registry._register(
        PromptBlockRegistration(name="turn_context", agents=["Agent"], builder=_unexpected_builder, scope="turn")
    )

    async def _load_db_prompt_blocks(_agent_name: str, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        assert include_disabled is True
        return []

    monkeypatch.setattr(db_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)

    context_blocks, db_rows = await db_blocks.build_registered_prompt_blocks(
        "Agent",
        registry=registry,
        preload_only=True,
    )

    assert context_blocks == {}
    assert db_rows == []


@pytest.mark.asyncio
async def test_build_blocks_empty_names_builds_nothing():
    registry = PromptBlockRegistry()

    async def _unexpected_builder() -> str:
        raise AssertionError("empty names should not build every block")

    registry._register(PromptBlockRegistration(name="cached_context", agents=["Agent"], builder=_unexpected_builder))

    assert await registry.build_blocks("Agent", names=[]) == {}
