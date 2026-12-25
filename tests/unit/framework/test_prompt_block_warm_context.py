from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.base import PromptBlockData
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.evals.context import active_prompt_eval_environment, eval_environment_prompt_catalog_scope
from agentflow_core.prompts import block_selection, db_blocks
from agentflow_core.prompts.block_registry import (
    PromptBlockRegistration,
    PromptBlockRegistry,
    prompt_block_is_preloadable,
    prompt_block_registry,
    static_block,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.prompt_blocks import prompt_block_row


@pytest.fixture(autouse=True)
def _clean_tool_context():
    clear_context()
    previous_tenant = get_current_tenant()
    set_current_tenant("tenant-a")
    yield
    clear_context()
    set_current_tenant(previous_tenant)


def _builder(name: str):
    async def _render() -> str:
        return f"{name} body"

    return _render


def _db_prompt_block(name: str, *, agents: list[str] | None = None, type: str = "static") -> PromptBlockData:
    return prompt_block_row(name, type=type, agents=agents or [])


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

    def _override(name: str, **fields: object) -> PromptBlockData:
        return prompt_block_row(name, type="dynamic", **fields)

    assert not prompt_block_is_preloadable(reg, _override("overridden_context", available=False))
    assert not prompt_block_is_preloadable(reg, _override("overridden_context", mode="real_time"))
    assert not prompt_block_is_preloadable(reg, _override("overridden_context", scope="turn", message="user"))

    turn_reg = PromptBlockRegistration(name="turn_context", builder=_builder("turn_context"), scope="turn")
    assert prompt_block_is_preloadable(turn_reg, _override("turn_context", scope="conversation", mode="cached"))


def test_filter_db_prompt_blocks_for_agent_drops_unregistered_dynamic_rows_for_other_agents():
    rows = [
        prompt_block_row("dynamic_global", type="dynamic", agents=["OtherAgent"]),
        prompt_block_row("static_other", agents=["OtherAgent"]),
        prompt_block_row("static_agent", agents=["Agent"]),
        prompt_block_row("disabled_static", agents=["Agent"], available=False),
    ]

    assert db_blocks.filter_db_prompt_blocks_for_agent(rows, "Agent", include_unavailable=True) == [
        rows[2],
        rows[3],
    ]
    assert db_blocks.filter_db_prompt_blocks_for_agent(rows, "Agent") == [rows[2]]


def test_registered_static_prompt_block_override_is_not_routed_as_extra_runtime_block():
    snapshot = dict(prompt_block_registry._blocks)
    try:
        static_block("tenant_role", "Code default role.", agents=["Agent"])
        static_block("disabled_role", "Code disabled role.", agents=["Agent"])
        rows = [
            prompt_block_row("tenant_role", agents=["Agent"], body="Tenant-specific role."),
            prompt_block_row("extra_context", agents=["Agent"], body="Extra context."),
            prompt_block_row("disabled_role", agents=["Agent"], body="Tenant disabled role.", available=False),
        ]

        assert block_selection.registered_prompt_block_overrides(rows) == {
            "tenant_role": rows[0],
            "disabled_role": rows[2],
            "extra_context": rows[1],
        }
        assert db_blocks.runtime_db_prompt_blocks(rows) == []
    finally:
        prompt_block_registry._blocks = snapshot


def test_registered_prompt_block_overrides_ignores_type_mismatched_db_rows():
    snapshot = dict(prompt_block_registry._blocks)
    try:
        prompt_block_registry._blocks = {}
        static_block("code_static", "Code static body.", agents=["Agent"], category="context")
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="code_dynamic",
                agents=["Agent"],
                builder=_builder("code_dynamic"),
            )
        )
        rows = [
            prompt_block_row("code_static", type="dynamic", agents=["Agent"]),
            prompt_block_row("code_dynamic", agents=["Agent"], body="Wrong kind."),
        ]

        assert block_selection.registered_prompt_block_overrides(rows) == {}
    finally:
        prompt_block_registry._blocks = snapshot


async def test_load_db_prompt_blocks_loads_canonical_rows_and_filters_locally(monkeypatch):
    queried_agent_names: list[str | None] = []

    class _FakeDB:
        async def list_prompt_blocks(
            self, agent_name: str | None = None, *, include_all_owned: bool = False, include_previous: bool = True
        ) -> list[PromptBlockData]:
            assert include_all_owned is True
            queried_agent_names.append(agent_name)
            return [
                _db_prompt_block("global_context", agents=[]),
                _db_prompt_block("agent_context", agents=["Agent"]),
            ]

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    monkeypatch.setattr(db_blocks, "get_database", _get_database)
    monkeypatch.setattr(db_blocks, "PromptStore", lambda db: db)

    rows = await db_blocks.load_db_prompt_blocks(
        "Agent",
        include_unavailable=True,
        include_all_dynamic_overrides=False,
    )

    assert queried_agent_names == [None]
    assert [row.name for row in rows] == ["global_context", "agent_context"]


async def test_load_db_prompt_blocks_queries_globally_and_filters_unregistered_retargeted_dynamic_rows(monkeypatch):
    queried_agent_names: list[str | None] = []

    class _FakeDB:
        async def list_prompt_blocks(
            self, agent_name: str | None = None, *, include_all_owned: bool = False, include_previous: bool = True
        ) -> list[PromptBlockData]:
            assert include_all_owned is True
            queried_agent_names.append(agent_name)
            return [_db_prompt_block("retargeted_context", agents=["OtherAgent"], type="dynamic")]

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    monkeypatch.setattr(db_blocks, "get_database", _get_database)
    monkeypatch.setattr(db_blocks, "PromptStore", lambda db: db)

    rows = await db_blocks.load_db_prompt_blocks("Agent", include_unavailable=True)

    assert queried_agent_names == [None]
    assert rows == []


async def test_load_db_prompt_blocks_raises_when_db_rows_cannot_load(monkeypatch):
    async def _get_database():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db_blocks, "get_database", _get_database)
    monkeypatch.setattr(db_blocks, "PromptStore", lambda db: db)

    with pytest.raises(db_blocks.PromptBlockRowsLoadError):
        await db_blocks.load_db_prompt_blocks("Agent", include_unavailable=True)


async def test_build_registered_prompt_blocks_preload_only_builds_preloadable_blocks(monkeypatch):
    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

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

    async def _load_db_prompt_blocks(
        _agent_name: str,
        *,
        owner_agent_id: str | None = None,
        include_unavailable: bool = False,
    ) -> list[PromptBlockData]:
        assert include_unavailable is True
        return [
            prompt_block_row("override_realtime", type="dynamic", mode="real_time"),
            prompt_block_row("override_cached", type="dynamic"),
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


async def test_build_registered_prompt_blocks_preload_only_noops_when_nothing_is_preloadable(monkeypatch):
    registry = PromptBlockRegistry()

    async def _unexpected_builder() -> str:
        raise AssertionError("preload_only should not build real-time blocks")

    registry._register(
        PromptBlockRegistration(name="turn_context", agents=["Agent"], builder=_unexpected_builder, scope="turn")
    )

    async def _load_db_prompt_blocks(
        _agent_name: str,
        *,
        owner_agent_id: str | None = None,
        include_unavailable: bool = False,
    ) -> list[PromptBlockData]:
        assert include_unavailable is True
        return []

    monkeypatch.setattr(db_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)

    context_blocks, db_rows = await db_blocks.build_registered_prompt_blocks(
        "Agent",
        registry=registry,
        preload_only=True,
    )

    assert context_blocks == {}
    assert db_rows == []


async def test_build_registered_prompt_blocks_can_reuse_preloaded_db_rows(monkeypatch):
    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    registry._register(PromptBlockRegistration(name="shared_context", agents=["Agent"], builder=_builder("shared")))

    async def _unexpected_load(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("preloaded db rows should avoid another DB load")

    monkeypatch.setattr(db_blocks, "load_db_prompt_blocks", _unexpected_load)

    context_blocks, db_rows = await db_blocks.build_registered_prompt_blocks(
        "Agent",
        registry=registry,
        db_prompt_blocks=[
            prompt_block_row("shared_context", type="dynamic", agents=["Agent"]),
            prompt_block_row("static_other", agents=["OtherAgent"], body="Other body."),
        ],
    )

    assert context_blocks == {"shared_context": "<shared_context>\nshared body\n</shared_context>"}
    assert db_rows == [prompt_block_row("shared_context", type="dynamic", agents=["Agent"])]


async def test_build_registered_prompt_blocks_applies_config_after_metadata_overrides(monkeypatch):
    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    registry._register(
        PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=_builder("retargeted_context"),
            configurable=True,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="unselected_context",
            agents=["Agent"],
            builder=_builder("unselected_context"),
            configurable=True,
        )
    )

    async def _load_db_prompt_blocks(
        _agent_name: str,
        *,
        owner_agent_id: str | None = None,
        include_unavailable: bool = False,
    ) -> list[PromptBlockData]:
        assert include_unavailable is True
        return [prompt_block_row("retargeted_context", type="dynamic", agents=["Agent"])]

    monkeypatch.setattr(db_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)

    context_blocks, _db_rows = await db_blocks.build_registered_prompt_blocks(
        "Agent",
        registry=registry,
        prompt_config={"block_ids": ["retargeted_context"]},
    )

    assert context_blocks == {
        "retargeted_context": "<retargeted_context>\nretargeted_context body\n</retargeted_context>"
    }


async def test_build_blocks_empty_names_builds_nothing():
    registry = PromptBlockRegistry()

    async def _unexpected_builder() -> str:
        raise AssertionError("empty names should not build every block")

    registry._register(PromptBlockRegistration(name="cached_context", agents=["Agent"], builder=_unexpected_builder))

    assert await registry.build_blocks("Agent", names=[]) == {}


async def test_build_blocks_ignores_non_targeted_disabled_metadata_override():
    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    registry._register(PromptBlockRegistration(name="shared_context", agents=["Agent"], builder=_builder("shared")))

    result = await registry.build_blocks(
        "Agent",
        metadata_overrides={
            "shared_context": prompt_block_row("shared_context", type="dynamic", agents=["OtherAgent"], available=False)
        },
    )

    assert result == {"shared_context": "<shared_context>\nshared body\n</shared_context>"}


async def test_build_blocks_omits_block_when_builder_raises_prompt_block_empty():
    """A builder that raises ``PromptBlockEmpty`` is dropped from the result."""
    from agentflow_core.prompts.errors import PromptBlockEmpty

    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def _empty_builder() -> str:
        raise PromptBlockEmpty()

    async def _content_builder() -> str:
        return "kept"

    registry._register(PromptBlockRegistration(name="empty_block", agents=["Agent"], builder=_empty_builder))
    registry._register(PromptBlockRegistration(name="kept_block", agents=["Agent"], builder=_content_builder))

    result = await registry.build_blocks("Agent")

    assert "empty_block" not in result
    assert result["kept_block"] == "<kept_block>\nkept\n</kept_block>"


async def test_build_blocks_writes_empty_cache_entry_when_builder_raises_prompt_block_empty():
    """Cacheable blocks short-circuit on the next request via an empty cache entry."""
    from agentflow_core.prompts.errors import PromptBlockEmpty

    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    call_count = 0

    async def _builder() -> str:
        nonlocal call_count
        call_count += 1
        raise PromptBlockEmpty()

    registry._register(PromptBlockRegistration(name="empty_cached_block", agents=["Agent"], builder=_builder))

    await registry.build_blocks("Agent")
    assert call_count == 1

    cache_keys = [k for k in registry._cache if k.block_name == "empty_cached_block"]
    assert len(cache_keys) == 1
    cached_content, _, _ = registry._cache[cache_keys[0]]
    assert cached_content == ""

    # Second build hits the empty cache entry and never re-runs the builder.
    await registry.build_blocks("Agent")
    assert call_count == 1


async def test_build_blocks_does_not_propagate_prompt_block_empty_with_raise_on_error():
    """``raise_on_error=True`` re-raises real failures but still treats empty as a normal omit."""
    from agentflow_core.prompts.errors import PromptBlockEmpty

    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def _empty_builder() -> str:
        raise PromptBlockEmpty()

    registry._register(PromptBlockRegistration(name="empty_block", agents=["Agent"], builder=_empty_builder))

    # Must not bubble PromptBlockEmpty even when raise_on_error is set.
    result = await registry.build_blocks("Agent", raise_on_error=True)
    assert result == {}


async def test_evaluation_excludes_enrichment_before_cache_and_partitions_supported_builder_content():
    """Warmed human/tenant content cannot enter candidate or judge prompts, including body overrides."""
    set_current_tenant("prompt-eval-test")
    set_full_context_fixture(
        bearer_token=None, tenant_id="prompt-eval-test", user_id=canonical_test_user_id("prompt-owner")
    )
    registry = PromptBlockRegistry()
    calls: list[str] = []

    async def private_context() -> str:
        calls.append("private")
        return "HUMAN_PRIVATE_CANARY"

    async def catalog() -> str:
        environment = active_prompt_eval_environment()
        calls.append(f"catalog:{environment}")
        return f"Catalog for {environment}"

    registry._register(PromptBlockRegistration(name="private_context", builder=private_context, cache_scope="tenant"))
    registry._register(
        PromptBlockRegistration(name="catalog", builder=catalog, cache_scope="tenant", supports_evaluation=True)
    )
    ordinary = await registry.build_blocks("Agent")
    assert "HUMAN_PRIVATE_CANARY" in ordinary["private_context"]
    assert "Catalog for None" in ordinary["catalog"]

    for environment in ("generic", "other-world", None):
        with eval_environment_prompt_catalog_scope(environment, is_evaluation=True):
            rendered = await registry.build_blocks(
                "Agent",
                metadata_overrides={
                    "private_context": prompt_block_row(
                        "private_context", type="dynamic", body="OVERRIDE_PRIVATE_CANARY"
                    )
                },
            )
            assert rendered == {"catalog": f"<catalog>\nCatalog for {environment}\n</catalog>"}
            assert await registry.build_blocks("Agent") == rendered
    assert Counter(calls) == {"private": 1, "catalog:None": 2, "catalog:generic": 1, "catalog:other-world": 1}
    assert await registry.build_blocks("Agent") == ordinary
