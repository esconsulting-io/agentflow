from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

import pytest

from framework.context.tool_context import clear_context
from framework.database.base import PromptBlockData
from framework.evals.context import active_prompt_eval_environment, eval_environment_prompt_catalog_scope
from framework.prompts import db_blocks
from framework.prompts.block_registry import (
    PromptBlockRegistration,
    PromptBlockRegistry,
    prompt_block_is_preloadable,
    prompt_block_registry,
    static_block,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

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


def _db_prompt_block(name: str, *, agents: list[str] | None = None, type: str = "static") -> PromptBlockData:
    now = datetime(2026, 1, 1)
    return PromptBlockData(
        id=f"pb_{name}",
        name=name,
        type=type,
        agents=agents or [],
        body="body" if type == "static" else None,
        created_at=now,
        updated_at=now,
    )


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


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"enabled": "false"}, "enabled must be a boolean"),
        ({"mode": " cached "}, "Invalid prompt block mode"),
        ({"scope": "session"}, "Invalid prompt block scope"),
        ({"scope": "turn", "message": "system"}, "message must be 'user'"),
    ],
)
def test_prompt_block_is_preloadable_rejects_malformed_metadata_override(
    override: dict[str, object],
    message: str,
):
    reg = PromptBlockRegistration(name="overridden_context", builder=_builder("overridden_context"))

    with pytest.raises(ValueError, match=message):
        prompt_block_is_preloadable(reg, override)


def test_filter_db_prompt_blocks_for_agent_drops_unregistered_dynamic_rows_for_other_agents():
    rows = [
        {
            "name": "dynamic_global",
            "type": "dynamic",
            "agents": ["OtherAgent"],
            "owner_agent_id": None,
            "enabled": True,
        },
        {
            "name": "static_other",
            "type": "static",
            "agents": ["OtherAgent"],
            "owner_agent_id": None,
            "enabled": True,
        },
        {
            "name": "static_agent",
            "type": "static",
            "agents": ["Agent"],
            "owner_agent_id": None,
            "enabled": True,
        },
        {
            "name": "disabled_static",
            "type": "static",
            "agents": ["Agent"],
            "owner_agent_id": None,
            "enabled": False,
        },
    ]

    assert db_blocks.filter_db_prompt_blocks_for_agent(rows, "Agent", include_disabled=True) == [
        rows[2],
        rows[3],
    ]
    assert db_blocks.filter_db_prompt_blocks_for_agent(rows, "Agent") == [rows[2]]


def test_prompt_block_data_to_dict_uses_json_safe_timestamps():
    block = db_blocks.prompt_block_data_to_dict(_db_prompt_block("global_context"))

    assert block["created_at"] == "2026-01-01T00:00:00"
    assert block["updated_at"] == "2026-01-01T00:00:00"


def test_registered_static_prompt_block_override_is_not_routed_as_extra_runtime_block():
    snapshot = dict(prompt_block_registry._blocks)
    try:
        static_block("tenant_role", "Code default role.", agents=["Agent"])
        static_block("disabled_role", "Code disabled role.", agents=["Agent"])
        rows = [
            {
                "name": "tenant_role",
                "type": "static",
                "agents": ["Agent"],
                "body": "Tenant-specific role.",
                "enabled": True,
            },
            {
                "name": "extra_context",
                "type": "static",
                "agents": ["Agent"],
                "body": "Extra context.",
                "enabled": True,
            },
            {
                "name": "disabled_role",
                "type": "static",
                "agents": ["Agent"],
                "body": "Tenant disabled role.",
                "enabled": False,
            },
        ]

        assert db_blocks.registered_prompt_block_overrides(rows) == {
            "tenant_role": {
                "name": "tenant_role",
                "type": "static",
                "agents": ["Agent"],
                "body": "Tenant-specific role.",
                "enabled": True,
                "content": "Tenant-specific role.",
            },
            "disabled_role": {
                "name": "disabled_role",
                "type": "static",
                "agents": ["Agent"],
                "body": "Tenant disabled role.",
                "enabled": False,
                "content": "Tenant disabled role.",
            },
            "extra_context": {
                "name": "extra_context",
                "type": "static",
                "agents": ["Agent"],
                "body": "Extra context.",
                "enabled": True,
                "content": "Extra context.",
            },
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
            {
                "name": "code_static",
                "type": "dynamic",
                "agents": ["Agent"],
                "body": None,
                "enabled": True,
            },
            {
                "name": "code_dynamic",
                "type": "static",
                "agents": ["Agent"],
                "body": "Wrong kind.",
                "enabled": True,
            },
        ]

        assert db_blocks.registered_prompt_block_overrides(rows) == {}
    finally:
        prompt_block_registry._blocks = snapshot


@pytest.mark.asyncio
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

    rows = await db_blocks.load_db_prompt_blocks(
        "Agent",
        include_disabled=True,
        include_all_dynamic_overrides=False,
    )

    assert queried_agent_names == [None]
    assert [row["name"] for row in rows] == ["global_context", "agent_context"]


@pytest.mark.asyncio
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

    rows = await db_blocks.load_db_prompt_blocks("Agent", include_disabled=True)

    assert queried_agent_names == [None]
    assert rows == []


@pytest.mark.asyncio
async def test_load_db_prompt_blocks_caches_canonical_tenant_rows(monkeypatch):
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
                _db_prompt_block("other_context", agents=["OtherAgent"]),
            ]

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(db_blocks, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        db_blocks,
        "_db_prompt_block_rows_cache",
        db_blocks.SharedCache(cache_name="db_prompt_block_rows_test", ttl_sec=60),
    )
    monkeypatch.setattr(db_blocks, "get_database", _get_database)

    first = await db_blocks.load_db_prompt_blocks(
        "Agent",
        include_disabled=True,
        include_all_dynamic_overrides=False,
    )
    second = await db_blocks.load_db_prompt_blocks(
        "Agent",
        include_disabled=True,
        include_all_dynamic_overrides=False,
    )
    await db_blocks.invalidate_db_prompt_block_rows_cache("tenant-a")
    third = await db_blocks.load_db_prompt_blocks(
        "Agent",
        include_disabled=True,
        include_all_dynamic_overrides=False,
    )

    assert queried_agent_names == [None, None]
    assert [row["name"] for row in first] == ["global_context", "agent_context"]
    assert [row["name"] for row in second] == ["global_context", "agent_context"]
    assert [row["name"] for row in third] == ["global_context", "agent_context"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_rows",
    [
        [{"name": "malformed"}],
        [
            {
                **db_blocks.prompt_block_data_to_dict(_db_prompt_block("global_context")),
                "unexpected_extra": True,
            }
        ],
    ],
)
async def test_load_db_prompt_blocks_treats_malformed_cached_rows_as_miss(
    monkeypatch: pytest.MonkeyPatch,
    malformed_rows: list[dict[str, Any]],
) -> None:
    queried_agent_names: list[str | None] = []
    cache = db_blocks.SharedCache(cache_name="db_prompt_block_rows_malformed_test", ttl_sec=60)

    class _FakeDB:
        async def list_prompt_blocks(
            self, agent_name: str | None = None, *, include_all_owned: bool = False, include_previous: bool = True
        ) -> list[PromptBlockData]:
            assert include_all_owned is True
            queried_agent_names.append(agent_name)
            return [_db_prompt_block("global_context", agents=[])]

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(db_blocks, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(db_blocks, "_db_prompt_block_rows_cache", cache)
    monkeypatch.setattr(db_blocks, "get_database", _get_database)

    await cache.set("tenant-a:active", malformed_rows)
    rows = await db_blocks.load_db_prompt_blocks("Agent", include_disabled=True)

    assert queried_agent_names == [None]
    assert [row["name"] for row in rows] == ["global_context"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_row",
    [
        _db_prompt_block("global_context").model_copy(update={"mode": " cached "}),
        _db_prompt_block("global_context").model_copy(update={"scope": "turn", "message": "system"}),
        _db_prompt_block("global_context").model_copy(update={"agents": ["all_agents"]}),
        _db_prompt_block("global_context").model_copy(update={"tags": [" reminder "]}),
        _db_prompt_block("global_context").model_copy(update={"body": None}),
        _db_prompt_block("global_context").model_copy(update={"body": ""}),
        _db_prompt_block("global_context", type="dynamic").model_copy(update={"body": ""}),
    ],
)
async def test_load_db_prompt_blocks_rejects_malformed_db_rows(
    monkeypatch: pytest.MonkeyPatch,
    malformed_row: PromptBlockData,
) -> None:
    class _FakeDB:
        async def list_prompt_blocks(
            self, agent_name: str | None = None, *, include_all_owned: bool = False, include_previous: bool = True
        ) -> list[PromptBlockData]:
            assert include_all_owned is True
            return [malformed_row]

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(db_blocks, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        db_blocks,
        "_db_prompt_block_rows_cache",
        db_blocks.SharedCache(cache_name="bad_rows", ttl_sec=60),
    )
    monkeypatch.setattr(db_blocks, "get_database", _get_database)

    with pytest.raises(db_blocks.PromptBlockRowsLoadError):
        await db_blocks.load_db_prompt_blocks("Agent", include_disabled=True)


@pytest.mark.asyncio
async def test_load_db_prompt_blocks_raises_when_db_rows_cannot_load(monkeypatch):
    cache = db_blocks.SharedCache(cache_name="db_prompt_block_rows_failure_test", ttl_sec=60)

    async def _get_database():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(db_blocks, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(db_blocks, "_db_prompt_block_rows_cache", cache)
    monkeypatch.setattr(db_blocks, "get_database", _get_database)

    with pytest.raises(db_blocks.PromptBlockRowsLoadError):
        await db_blocks.load_db_prompt_blocks("Agent", include_disabled=True)


@pytest.mark.asyncio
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
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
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

    async def _load_db_prompt_blocks(
        _agent_name: str,
        *,
        owner_agent_id: str | None = None,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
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
            {
                "name": "shared_context",
                "type": "dynamic",
                "body": None,
                "agents": ["Agent"],
                "owner_agent_id": None,
                "enabled": True,
            },
            {
                "name": "static_other",
                "type": "static",
                "body": "Other body.",
                "agents": ["OtherAgent"],
                "owner_agent_id": None,
                "enabled": True,
            },
        ],
    )

    assert context_blocks == {"shared_context": "<shared_context>\nshared body\n</shared_context>"}
    assert db_rows == [
        {
            "name": "shared_context",
            "type": "dynamic",
            "body": None,
            "agents": ["Agent"],
            "owner_agent_id": None,
            "enabled": True,
        }
    ]


@pytest.mark.asyncio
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
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        assert include_disabled is True
        return [
            {
                "name": "retargeted_context",
                "type": "dynamic",
                "agents": ["Agent"],
                "enabled": True,
            }
        ]

    monkeypatch.setattr(db_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)

    context_blocks, _db_rows = await db_blocks.build_registered_prompt_blocks(
        "Agent",
        registry=registry,
        prompt_config={"block_ids": ["retargeted_context"]},
    )

    assert context_blocks == {
        "retargeted_context": "<retargeted_context>\nretargeted_context body\n</retargeted_context>"
    }


@pytest.mark.asyncio
async def test_build_blocks_empty_names_builds_nothing():
    registry = PromptBlockRegistry()

    async def _unexpected_builder() -> str:
        raise AssertionError("empty names should not build every block")

    registry._register(PromptBlockRegistration(name="cached_context", agents=["Agent"], builder=_unexpected_builder))

    assert await registry.build_blocks("Agent", names=[]) == {}


@pytest.mark.asyncio
async def test_build_blocks_ignores_non_targeted_disabled_metadata_override():
    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    registry._register(PromptBlockRegistration(name="shared_context", agents=["Agent"], builder=_builder("shared")))

    result = await registry.build_blocks(
        "Agent",
        metadata_overrides={"shared_context": {"agents": ["OtherAgent"], "enabled": False}},
    )

    assert result == {"shared_context": "<shared_context>\nshared body\n</shared_context>"}


@pytest.mark.asyncio
async def test_build_blocks_ignores_blank_dynamic_content_override():
    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    registry._register(PromptBlockRegistration(name="shared_context", agents=["Agent"], builder=_builder("shared")))

    result = await registry.build_blocks(
        "Agent",
        metadata_overrides={"shared_context": {"type": "dynamic", "body": "", "content": ""}},
    )

    assert result == {"shared_context": "<shared_context>\nshared body\n</shared_context>"}


@pytest.mark.asyncio
async def test_build_blocks_omits_block_when_builder_raises_prompt_block_empty():
    """A builder that raises ``PromptBlockEmpty`` is dropped from the result."""
    from framework.prompts.block_registry import PromptBlockEmpty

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


@pytest.mark.asyncio
async def test_build_blocks_writes_empty_cache_entry_when_builder_raises_prompt_block_empty():
    """Cacheable blocks short-circuit on the next request via an empty cache entry."""
    from framework.prompts.block_registry import PromptBlockEmpty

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


@pytest.mark.asyncio
async def test_build_blocks_does_not_propagate_prompt_block_empty_with_raise_on_error():
    """``raise_on_error=True`` re-raises real failures but still treats empty as a normal omit."""
    from framework.prompts.block_registry import PromptBlockEmpty

    registry = PromptBlockRegistry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def _empty_builder() -> str:
        raise PromptBlockEmpty()

    registry._register(PromptBlockRegistration(name="empty_block", agents=["Agent"], builder=_empty_builder))

    # Must not bubble PromptBlockEmpty even when raise_on_error is set.
    result = await registry.build_blocks("Agent", raise_on_error=True)
    assert result == {}


@pytest.mark.asyncio
async def test_evaluation_excludes_enrichment_before_cache_and_partitions_supported_builder_content():
    """Warmed human/tenant content cannot enter candidate or judge prompts, including body overrides."""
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

    for environment in ("core", "other-world", None):
        with eval_environment_prompt_catalog_scope(environment, is_evaluation=True):
            rendered = await registry.build_blocks(
                "Agent", metadata_overrides={"private_context": {"content": "OVERRIDE_PRIVATE_CANARY"}}
            )
            assert rendered == {"catalog": f"<catalog>\n\nCatalog for {environment}\n\n</catalog>"}
            assert await registry.build_blocks("Agent") == rendered
    assert Counter(calls) == {"private": 1, "catalog:None": 2, "catalog:core": 1, "catalog:other-world": 1}
    assert await registry.build_blocks("Agent") == ordinary
