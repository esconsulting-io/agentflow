"""Verify the curated OpenRouter seed is durable and does not rewrite tenants."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

from framework.llm.model_registry import (
    DEFAULT_ENABLED_MODEL_IDS,
    clear_spec_overrides,
    get_agentflow_model_catalog_ids,
)

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0160_curate_openrouter_default_models"))


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def alter_column(self, table: str, column: str, **kwargs: object) -> None:
        self.calls.append(("alter_column", (table, column, kwargs)))


def _run(direction: str) -> list[tuple[str, Any]]:
    module = _load_migration_module()
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        getattr(module, direction)()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    return fake_op.calls


def _server_default_models(default: object) -> tuple[str, ...]:
    import json

    value = str(default)
    return tuple(json.loads(value.removeprefix("'").removesuffix("'::jsonb")))


def test_upgrade_only_updates_the_database_default() -> None:
    module = _load_migration_module()
    assert module.down_revision == "0159_prompt_injection_guardrail"

    calls = _run("upgrade")
    assert [name for name, _ in calls] == ["alter_column"]

    table, column, kwargs = calls[0][1]
    assert (table, column) == ("tenant_config", "llm_enabled_models")
    assert _server_default_models(kwargs["server_default"]) == DEFAULT_ENABLED_MODEL_IDS

    assert "openrouter/openai/gpt-5.4" not in _server_default_models(kwargs["server_default"])


def test_downgrade_does_not_retain_a_legacy_seed() -> None:
    calls = _run("downgrade")

    table, column, kwargs = calls[0][1]
    assert (table, column) == ("tenant_config", "llm_enabled_models")
    assert not any(model.startswith("openrouter/") for model in _server_default_models(kwargs["server_default"]))


def test_seeded_openrouter_models_are_available_without_a_catalog_snapshot() -> None:
    clear_spec_overrides()

    openrouter_defaults = {model for model in DEFAULT_ENABLED_MODEL_IDS if model.startswith("openrouter/")}

    assert openrouter_defaults <= set(get_agentflow_model_catalog_ids())
