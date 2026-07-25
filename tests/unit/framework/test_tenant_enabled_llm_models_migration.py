"""Pin the tenant model-selection allowlist migration."""

from __future__ import annotations

import importlib
import json
from typing import Any

import pytest

from framework.database.migration_models import LLMConfigurationModel, TenantConfigModel
from framework.llm.model_registry import is_agentflow_model_catalog_id

pytestmark = pytest.mark.unit

_CUTOVER_OPENROUTER_MODELS = {
    "openrouter/anthropic/claude-haiku-4.5",
    "openrouter/anthropic/claude-opus-4.8",
    "openrouter/anthropic/claude-sonnet-4.6",
    "openrouter/google/gemini-3.1-pro-preview",
    "openrouter/google/gemini-3.5-flash",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/openai/gpt-5.4",
    "openrouter/openai/gpt-5.4-mini",
    "openrouter/openai/gpt-5.4-nano",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/x-ai/grok-4.3",
}


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0152_tenant_enabled_llm_models"))


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def add_column(self, table: str, column: object) -> None:
        self.calls.append(("add_column", (table, column)))

    def execute(self, statement: object) -> None:
        self.calls.append(("execute", statement))

    def alter_column(self, table: str, column: str, **kwargs: object) -> None:
        self.calls.append(("alter_column", (table, column, kwargs)))

    def drop_column(self, table: str, column: str) -> None:
        self.calls.append(("drop_column", (table, column)))


def _run(direction: str) -> list[tuple[str, Any]]:
    module = _load_migration_module()
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        getattr(module, direction)()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    return fake_op.calls


def test_tenant_enabled_models_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0152_tenant_enabled_llm_models"
    assert module.down_revision == "0151_remove_retired_user_settings"


def test_tenant_config_orm_keeps_both_rollout_columns() -> None:
    assert "llm_disabled_models" in TenantConfigModel.__table__.columns
    assert "llm_enabled_models" in TenantConfigModel.__table__.columns
    assert LLMConfigurationModel.__table__.columns["allowed_models"].nullable is False


def test_upgrade_preserves_existing_access_without_enabling_discovered_models() -> None:
    calls = _run("upgrade")

    assert [call[0] for call in calls] == ["add_column", "execute", "execute", "alter_column"]
    table, column = calls[0][1]
    assert table == "tenant_config"
    assert column.name == "llm_enabled_models"
    assert "openai/gpt-5.5" in str(column.server_default.arg)

    statement = calls[1][1]
    sql = str(statement)
    assert "SET llm_enabled_models" in sql
    assert "llm_disabled_models" in sql
    assert "WITH ORDINALITY" in sql

    cutover_models = json.loads(statement._bindparams["cutover_models"].value)
    assert "openai/gpt-5.5" in cutover_models
    assert "openrouter/anthropic/claude-opus-4.8" in cutover_models
    assert len(cutover_models) == len(set(cutover_models))
    assert all(is_agentflow_model_catalog_id(model_id) for model_id in cutover_models)
    assert {model_id for model_id in cutover_models if model_id.startswith("openrouter/")} == (
        _CUTOVER_OPENROUTER_MODELS
    )

    null_backfill = str(calls[2][1])
    assert "UPDATE llm_configurations" in null_backfill
    assert "WHERE allowed_models IS NULL" in null_backfill

    table, column, kwargs = calls[3][1]
    assert (table, column) == ("llm_configurations", "allowed_models")
    assert kwargs["nullable"] is False
    assert str(kwargs["server_default"]) == "'[]'::jsonb"


def test_downgrade_rebuilds_the_legacy_denylist_before_dropping_the_new_column() -> None:
    calls = _run("downgrade")

    assert calls[0][0] == "alter_column"
    table, column, kwargs = calls[0][1]
    assert (table, column) == ("llm_configurations", "allowed_models")
    assert kwargs["nullable"] is True
    assert kwargs["server_default"] is None

    statement = calls[1][1]
    sql = str(statement)
    assert "SET llm_disabled_models" in sql
    assert "llm_enabled_models" in sql
    assert "UNION ALL" in sql
    cutover_models = json.loads(statement._bindparams["cutover_models"].value)
    assert {model_id for model_id in cutover_models if model_id.startswith("openrouter/")} == (
        _CUTOVER_OPENROUTER_MODELS
    )

    assert calls[2] == ("drop_column", ("tenant_config", "llm_enabled_models"))
