"""Regression tests for the configured-prompt cache key in ``PromptMixin``.

The cache key is built from a canonical JSON encoding of ``prompt_config``
(``json.dumps(..., sort_keys=True)``) and used directly as the dict key —
no separate digest. These tests pin the observable cache behaviour:

- Identical configs hit the cache once built.
- Configs that differ only in key ordering are treated as the same entry
  (the canonical sort means ``{"a":1,"b":2}`` and ``{"b":2,"a":1}`` map
  to the same key).
- Distinct configs occupy distinct cache slots.
- TTL expiry rebuilds; LRU touch keeps recently-used entries alive when
  the cache fills.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.models.enums import ExecutionType

pytestmark = pytest.mark.unit


class _MixinHost(PromptMixin):
    """Minimal stub that surfaces ``_build_configured_system_prompt`` without
    pulling in the full ``Agent`` constructor."""

    def __init__(self, name: str = "TestAgent"):
        self.name = name
        self.role = ExecutionType.AGENT
        self.config = SimpleNamespace(custom_instructions=None)
        self._configured_prompt_cache: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._db_agent_id = None
        self._include_datetime: bool | None = None


class _StubBuilder:
    """Stand-in for ``PromptBuilder`` that records calls and returns a deterministic prompt."""

    instances: list[_StubBuilder] = []

    def __init__(self, agent_name: str, *, role: Any = None):
        self.agent_name = agent_name
        self.role = role
        self.enabled_blocks: list[str] | None = None
        self.custom_instructions: str | None = None
        self.block_overrides: dict[str, str] = {}
        _StubBuilder.instances.append(self)

    def set_enabled_blocks(self, blocks: list[str], *, load_missing_known_blocks: bool = False) -> None:
        self.enabled_blocks = list(blocks)

    def set_custom_instructions(self, text: str) -> None:
        self.custom_instructions = text

    def set_block_contents(self, overrides: dict[str, str]) -> None:
        self.block_overrides = dict(overrides)

    def build(self) -> SimpleNamespace:
        # Tag the rendered prompt with the call index so the test can tell
        # rebuilds apart from cache hits.
        return SimpleNamespace(
            prompt=f"prompt#{len(_StubBuilder.instances)}::{self.agent_name}::{self.enabled_blocks}",
        )


@pytest.fixture(autouse=True)
def _reset_stub_builder() -> Iterator[None]:
    _StubBuilder.instances = []

    def _allowed_static_blocks(
        _agent_name: str,
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, Any] | None = None,
    ) -> list[str]:
        blocks = ["a", "b", "communication", "fresh-config", "role"]
        if isinstance(prompt_block_overrides, dict) and prompt_block_overrides.get("role", {}).get("enabled") is False:
            return [block for block in blocks if block != "role"]
        return blocks

    with (
        patch("framework.agents._prompt_mixin.PromptBuilder", _StubBuilder),
        patch("framework.agents._prompt_mixin.get_agent_blocks_with_overrides", _allowed_static_blocks),
    ):
        yield
    _StubBuilder.instances = []


def _config(static_block_ids: list[str], **extra: Any) -> dict[str, Any]:
    return {"static_block_ids": static_block_ids, **extra}


def _cache_key(static_block_ids: list[str], custom_instructions: str | None = None) -> str:
    return json.dumps(
        {
            "custom_instructions": custom_instructions,
            "static_block_ids": static_block_ids,
        },
        sort_keys=True,
    )


# ---------------------------------------------------------------------------
# Cache hit / miss
# ---------------------------------------------------------------------------


def test_returns_none_when_static_block_ids_missing_or_malformed():
    host = _MixinHost()
    assert host._build_configured_system_prompt({}) is None
    assert host._build_configured_system_prompt({"static_block_ids": "not-a-list"}) is None
    assert _StubBuilder.instances == []


def test_empty_static_block_ids_is_authoritative():
    host = _MixinHost()
    rendered = host._build_configured_system_prompt({"static_block_ids": []})

    assert rendered is not None
    assert len(_StubBuilder.instances) == 1
    assert _StubBuilder.instances[0].enabled_blocks == []


def test_first_call_builds_and_caches():
    host = _MixinHost()
    cfg = _config(["role", "communication"])

    rendered = host._build_configured_system_prompt(cfg)

    assert rendered is not None
    assert len(_StubBuilder.instances) == 1
    expected_key = _cache_key(["role", "communication"])
    assert expected_key in host._configured_prompt_cache
    cached_prompt, _ = host._configured_prompt_cache[expected_key]
    assert cached_prompt == rendered


def test_repeat_call_with_same_config_hits_cache():
    host = _MixinHost()
    cfg = _config(["role"])

    first = host._build_configured_system_prompt(cfg)
    second = host._build_configured_system_prompt(cfg)

    assert first == second
    # Builder must not be re-invoked on a cache hit.
    assert len(_StubBuilder.instances) == 1


def test_key_ordering_does_not_affect_cache_lookup():
    """Configs that differ only in dict key ordering must map to the same
    cache entry — ``json.dumps(..., sort_keys=True)`` canonicalises ordering.
    """
    host = _MixinHost()
    cfg_ab = {"static_block_ids": ["role"], "custom_instructions": "be terse"}
    cfg_ba = {"custom_instructions": "be terse", "static_block_ids": ["role"]}

    first = host._build_configured_system_prompt(cfg_ab)
    second = host._build_configured_system_prompt(cfg_ba)

    assert first == second
    assert len(_StubBuilder.instances) == 1
    assert len(host._configured_prompt_cache) == 1


def test_context_config_does_not_affect_static_prompt_cache_key():
    host = _MixinHost()
    cfg_a = _config(["role"], dynamic_block_ids=["available_skills"], last_updated="first")
    cfg_b = _config(["role"], dynamic_block_ids=[], last_updated="second")

    first = host._build_configured_system_prompt(cfg_a)
    second = host._build_configured_system_prompt(cfg_b)

    assert first == second
    assert len(_StubBuilder.instances) == 1
    assert list(host._configured_prompt_cache) == [_cache_key(["role"])]


def test_distinct_configs_occupy_distinct_cache_slots():
    host = _MixinHost()
    cfg_a = _config(["role"])
    cfg_b = _config(["role", "communication"])

    rendered_a = host._build_configured_system_prompt(cfg_a)
    rendered_b = host._build_configured_system_prompt(cfg_b)

    assert rendered_a != rendered_b
    assert len(_StubBuilder.instances) == 2
    assert len(host._configured_prompt_cache) == 2


def test_custom_instructions_difference_creates_separate_cache_entry():
    """Two configs with same blocks but different custom_instructions are
    distinct cache entries — they render different prompts.
    """
    host = _MixinHost()
    cfg_a = _config(["role"], custom_instructions="be terse")
    cfg_b = _config(["role"], custom_instructions="be verbose")

    host._build_configured_system_prompt(cfg_a)
    host._build_configured_system_prompt(cfg_b)

    assert len(host._configured_prompt_cache) == 2
    assert len(_StubBuilder.instances) == 2


def test_static_content_override_is_part_of_cache_key():
    host = _MixinHost()
    cfg = _config(["communication"])

    first = host._build_configured_system_prompt(
        cfg,
        prompt_block_overrides={"communication": {"type": "static", "content": "Tenant communication A"}},
    )
    second = host._build_configured_system_prompt(
        cfg,
        prompt_block_overrides={"communication": {"type": "static", "content": "Tenant communication B"}},
    )

    assert first != second
    assert len(_StubBuilder.instances) == 2
    assert _StubBuilder.instances[0].block_overrides == {"communication": "Tenant communication A"}
    assert _StubBuilder.instances[1].block_overrides == {"communication": "Tenant communication B"}
    assert len(host._configured_prompt_cache) == 2


def test_configured_system_prompt_rejects_disabled_static_override():
    host = _MixinHost(name="MainAgent")

    rendered = host._build_configured_system_prompt(
        _config(["soul", "role", "constitution"]),
        prompt_block_overrides={"role": {"type": "static", "enabled": False, "content": "Tenant role"}},
    )

    assert rendered is None
    assert _StubBuilder.instances == []
    assert host._configured_prompt_cache == {}


def test_default_system_prompt_uses_static_content_override():
    host = _MixinHost()
    captured: dict[str, Any] = {}

    def _build_prompt(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(prompt=kwargs["block_overrides"]["communication"]["content"])

    with (
        patch(
            "framework.agents._prompt_mixin.get_agent_blocks_with_overrides",
            lambda _agent_name, **_kwargs: ["soul", "communication", "constitution"],
        ),
        patch("framework.agents._prompt_mixin.build_prompt", _build_prompt),
    ):
        rendered = host._build_default_system_prompt_with_overrides(
            {"communication": {"type": "static", "content": "Tenant communication override."}}
        )

    assert rendered == "Tenant communication override."
    assert captured["agent_name"] == "TestAgent"
    assert captured["blocks"] == ["soul", "communication", "constitution"]
    assert captured["block_overrides"] == {"communication": {"content": "Tenant communication override."}}


def test_default_system_prompt_filters_disabled_static_override():
    host = _MixinHost()
    captured: dict[str, Any] = {}

    def _build_prompt(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(prompt="default without disabled block")

    with (
        patch(
            "framework.agents._prompt_mixin.get_agent_blocks_with_overrides",
            lambda _agent_name, **_kwargs: ["soul", "constitution"],
        ),
        patch("framework.agents._prompt_mixin.build_prompt", _build_prompt),
    ):
        rendered = host._build_default_system_prompt_with_overrides(
            {"role": {"type": "static", "enabled": False, "content": "Tenant role override."}}
        )

    assert rendered == "default without disabled block"
    assert captured["blocks"] == ["soul", "constitution"]
    assert captured["block_overrides"] == {}


# ---------------------------------------------------------------------------
# TTL expiry
# ---------------------------------------------------------------------------


def test_expired_entry_is_rebuilt():
    host = _MixinHost()
    cfg = _config(["role"])

    # Patch the monotonic clock to drive expiry deterministically.
    times = iter([0.0, 1.0, 1000.0, 1000.0])

    def fake_monotonic() -> float:
        return next(times)

    with patch("framework.agents._prompt_mixin.time.monotonic", fake_monotonic):
        first = host._build_configured_system_prompt(cfg)  # write @ t=0
        cached = host._build_configured_system_prompt(cfg)  # hit  @ t=1
        assert first == cached
        assert len(_StubBuilder.instances) == 1

        rebuilt = host._build_configured_system_prompt(cfg)  # miss @ t=1000 (TTL = 600s)
        # New build invoked, prompt content reflects the second builder call.
        assert len(_StubBuilder.instances) == 2
        assert rebuilt != first


# ---------------------------------------------------------------------------
# LRU eviction
# ---------------------------------------------------------------------------


def test_cache_hit_promotes_entry_to_most_recently_used():
    host = _MixinHost()
    cfg_a = _config(["a"])
    cfg_b = _config(["b"])
    host._build_configured_system_prompt(cfg_a)
    host._build_configured_system_prompt(cfg_b)
    # b is most-recent. Hitting a should move it to the end (most-recent).
    host._build_configured_system_prompt(cfg_a)

    keys = list(host._configured_prompt_cache.keys())
    assert keys[-1] == _cache_key(["a"])


def test_cache_evicts_least_recently_used_when_full():
    host = _MixinHost()
    # Pre-fill the cache to capacity (100). Use synthetic entries so we can
    # check eviction without invoking the builder 101 times.
    for i in range(100):
        host._configured_prompt_cache[f"prefilled-{i}"] = (f"content-{i}", 0.0)

    cfg_new = _config(["fresh-config"])
    host._build_configured_system_prompt(cfg_new)

    assert "prefilled-0" not in host._configured_prompt_cache
    assert _cache_key(["fresh-config"]) in host._configured_prompt_cache
    assert len(host._configured_prompt_cache) == 100
