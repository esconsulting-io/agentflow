"""Regression tests for configured prompt selection and tenant overrides."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.models.enums import ExecutionType
from framework.models.system_prompt_provenance import prompt_sha256
from framework.prompts.builder.prompt_builder import PromptBuilder
from framework.prompts.errors import PromptBlockContractError
from tests.fixtures.prompt_blocks import prompt_block_row


class _MixinHost(PromptMixin):
    """Minimal stub that surfaces ``_build_static_system_prompt`` without
    pulling in the full ``Agent`` constructor."""

    def __init__(self, name: str = "TestAgent"):
        self.name = name
        self.role = ExecutionType.AGENT
        self.config = SimpleNamespace()
        self._db_agent_id = None
        self._include_datetime: bool | None = None


class _StubBuilder:
    """Stand-in for ``PromptBuilder`` that records calls and returns a deterministic prompt."""

    instances: list[_StubBuilder] = []

    def __init__(self, agent_name: str, *, role: Any = None):
        self.agent_name = agent_name
        self.role = role
        self.selected_blocks: list[str] | None = None
        self.block_overrides: dict[str, str] = {}
        _StubBuilder.instances.append(self)

    def set_selected_blocks(self, blocks: list[str], *, load_missing_known_blocks: bool = False) -> None:
        self.selected_blocks = list(blocks)

    def set_block_contents(self, overrides: dict[str, str]) -> None:
        self.block_overrides = dict(overrides)

    def add_db_static_blocks(self, _overrides: dict[str, dict[str, Any]]) -> None:
        return None

    def build(self) -> SimpleNamespace:
        # Tag the rendered prompt with the call index so the test can tell
        # one build from another.
        return SimpleNamespace(
            prompt=f"prompt#{len(_StubBuilder.instances)}::{self.agent_name}::{self.selected_blocks}",
        )


@pytest.fixture(autouse=True)
def _reset_stub_builder(monkeypatch) -> Iterator[None]:
    _StubBuilder.instances = []

    def _allowed_static_blocks(
        _agent_name: str,
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, Any] | None = None,
    ) -> list[str]:
        blocks = ["a", "b", "communication", "fresh-config", "role"]
        role_override = (prompt_block_overrides or {}).get("role")
        if role_override is not None and not role_override.available:
            return [block for block in blocks if block != "role"]
        return blocks

    monkeypatch.setattr("framework.agents._prompt_mixin.PromptBuilder", _StubBuilder)
    monkeypatch.setattr("framework.agents._prompt_mixin.get_agent_blocks_with_overrides", _allowed_static_blocks)
    # One monkeypatch owner restores the fixture and per-test overrides in LIFO order.
    monkeypatch.setattr("framework.agents._prompt_mixin.build_prompt_block_catalog", lambda **_kwargs: [])
    monkeypatch.setattr(
        "framework.agents._prompt_mixin.project_prompt_block_ids", lambda _catalog, block_ids: list(block_ids)
    )
    yield
    _StubBuilder.instances = []


def _config(block_ids: list[str], **extra: Any) -> dict[str, Any]:
    return {"block_ids": block_ids, **extra}


def test_returns_none_when_block_ids_missing_or_malformed():
    host = _MixinHost()
    with pytest.raises(PromptBlockContractError, match="block_ids"):
        host._build_static_system_prompt({})
    with pytest.raises(PromptBlockContractError, match="block_ids"):
        host._build_static_system_prompt({"block_ids": "not-a-list"})
    assert _StubBuilder.instances == []


def test_empty_block_ids_is_authoritative():
    host = _MixinHost()
    rendered = host._build_static_system_prompt({"block_ids": []})

    assert rendered is not None
    assert len(_StubBuilder.instances) == 1
    assert _StubBuilder.instances[0].selected_blocks == []


def test_configured_system_prompt_rejects_disabled_static_override():
    host = _MixinHost(name="MainAgent")

    with pytest.raises(PromptBlockContractError):
        host._build_static_system_prompt(
            _config(["soul", "role", "constitution"]),
            prompt_block_overrides={"role": prompt_block_row("role", body="Tenant role", available=False)},
        )
    assert _StubBuilder.instances == []


def test_default_system_prompt_uses_static_content_override():
    host = _MixinHost()

    with patch(
        "framework.agents._prompt_mixin.get_agent_blocks_with_overrides",
        lambda _agent_name, **_kwargs: ["soul", "communication", "constitution"],
    ):
        rendered = host._build_static_system_prompt(
            None,
            prompt_block_overrides={
                "communication": prompt_block_row("communication", body="Tenant communication override.")
            },
        )

    (builder,) = _StubBuilder.instances
    assert rendered == "prompt#1::TestAgent::['soul', 'communication', 'constitution']"
    assert builder.agent_name == "TestAgent"
    assert builder.selected_blocks == ["soul", "communication", "constitution"]
    assert builder.block_overrides == {"communication": "Tenant communication override."}


def test_frozen_prompt_component_receipt_uses_the_selected_revision_and_exact_rendered_bytes(monkeypatch):
    monkeypatch.setattr("framework.agents._prompt_mixin.PromptBuilder", PromptBuilder)
    host = _MixinHost()
    components = []
    row = prompt_block_row("role", body="  Tenant role.\nSecond line.  ", revision=17)
    rendered = host._build_static_system_prompt(
        _config(["role"]), prompt_block_overrides={"role": row}, provenance_components=components
    )
    assert rendered == "<role>\nTenant role.\nSecond line.\n</role>"
    assert [component.model_dump() for component in components] == [
        {
            "name": "role",
            "layer": "tenant",
            "revision": 17,
            "sha256": prompt_sha256(rendered),
            "source_id": row.id,
            "owner_agent_id": row.owner_agent_id,
            "owner_scope": row.owner_scope,
        }
    ]


def test_default_system_prompt_filters_disabled_static_override():
    host = _MixinHost()

    with patch(
        "framework.agents._prompt_mixin.get_agent_blocks_with_overrides",
        lambda _agent_name, **_kwargs: ["soul", "constitution"],
    ):
        rendered = host._build_static_system_prompt(
            None,
            prompt_block_overrides={"role": prompt_block_row("role", body="Tenant role override.", available=False)},
        )

    (builder,) = _StubBuilder.instances
    assert rendered is not None
    assert builder.selected_blocks == ["soul", "constitution"]
    assert builder.block_overrides == {}


def test_default_tenant_override_failure_cannot_fall_back_to_framework_prompt():
    host = _MixinHost()
    with (
        patch("framework.agents._prompt_mixin.get_agent_blocks_with_overrides", return_value=["communication"]),
        patch.object(_StubBuilder, "build", side_effect=ValueError("Invalid tenant override")),
        pytest.raises(PromptBlockContractError, match="Failed to build static system prompt"),
    ):
        host._build_static_system_prompt(
            None,
            prompt_block_overrides={
                "communication": prompt_block_row("communication", body="Tenant-owned communication rules.")
            },
        )
