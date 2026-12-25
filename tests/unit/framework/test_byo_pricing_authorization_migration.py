"""Safety contracts for BYO provider pricing authorization persistence."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any

import pytest


class _Result:
    def __init__(self, scalar: int) -> None:
        self._scalar = scalar

    def scalar_one(self) -> int:
        return self._scalar


class _Connection:
    def __init__(self, custom_contract_count: int) -> None:
        self.custom_contract_count = custom_contract_count

    def execute(self, _statement: object) -> _Result:
        return _Result(self.custom_contract_count)


class _Op:
    def __init__(self, custom_contract_count: int = 0) -> None:
        self.connection = _Connection(custom_contract_count)
        self.added_columns: list[tuple[str, Any]] = []
        self.constraints: list[tuple[str, str, str]] = []
        self.dropped_constraints: list[tuple[str, str]] = []
        self.dropped_columns: list[tuple[str, str]] = []
        self.statements: list[str] = []

    def add_column(self, table_name: str, column: Any) -> None:
        self.added_columns.append((table_name, column))

    def execute(self, statement: Any) -> None:
        self.statements.append(" ".join(str(statement).split()))

    def create_check_constraint(self, name: str, table_name: str, condition: str) -> None:
        self.constraints.append((name, table_name, condition))

    def get_bind(self) -> _Connection:
        return self.connection

    def drop_constraint(self, name: str, table_name: str, **_kwargs: Any) -> None:
        self.dropped_constraints.append((name, table_name))

    def drop_column(self, table_name: str, column_name: str) -> None:
        self.dropped_columns.append((table_name, column_name))


def _migration() -> Any:
    return importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0213_byo_pricing_authorization")
    )


def _upgraded() -> _Op:
    migration = _migration()
    fake_op = _Op()
    original_op = migration.op
    migration.op = fake_op
    try:
        migration.upgrade()
    finally:
        migration.op = original_op
    return fake_op


@pytest.mark.protected_behavior("security-0298")
def test_upgrade_adds_the_pricing_contract_column_defaulting_new_rows_to_unconfigured() -> None:
    fake_op = _upgraded()

    [(table_name, column)] = fake_op.added_columns
    assert table_name == "llm_configurations"
    assert column.name == "pricing_authorization"
    assert column.nullable is False
    assert column.server_default.arg == "unconfigured"
    assert fake_op.constraints == [
        (
            "ck_llm_configurations_pricing_authorization",
            "llm_configurations",
            "pricing_authorization IN ('unconfigured', 'standard_list', 'scope_bound')",
        )
    ]


@pytest.mark.protected_behavior("security-0299")
def test_upgrade_backfills_pre_existing_configurations_to_their_legacy_contract() -> None:
    """Rows that predate the column keep billing at published list pricing.

    Without this backfill every pre-existing BYO configuration lands on
    ``unconfigured``, and the first LLM call after rollout raises in
    ``pricing_authorization_for_configuration`` until a human re-saves it.
    """
    fake_op = _upgraded()

    assert fake_op.statements == [
        "UPDATE llm_configurations SET pricing_authorization = 'standard_list' "
        "WHERE pricing_authorization = 'unconfigured'"
    ]


@pytest.mark.protected_behavior("security-0295")
def test_backfilled_configurations_resolve_without_raising() -> None:
    """The backfilled value is one the runtime resolver accepts; 'unconfigured' is not."""
    from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

    backfilled = SimpleNamespace(pricing_authorization="standard_list")
    assert TenantLLMService.pricing_authorization_for_configuration(backfilled) == "standard_list"

    unbackfilled = SimpleNamespace(pricing_authorization="unconfigured")
    assert TenantLLMService.pricing_authorization_for_configuration(unbackfilled) == "standard_list"


@pytest.mark.protected_behavior("security-0296")
def test_downgrade_preserves_custom_pricing_contracts() -> None:
    migration = _migration()
    fake_op = _Op(custom_contract_count=2)
    original_op = migration.op
    migration.op = fake_op
    try:
        with pytest.raises(RuntimeError, match="2 non-standard pricing contract"):
            migration.downgrade()
    finally:
        migration.op = original_op

    assert fake_op.dropped_constraints == []
    assert fake_op.dropped_columns == []


@pytest.mark.protected_behavior("security-0297")
def test_downgrade_removes_standard_list_contract_column() -> None:
    migration = _migration()
    fake_op = _Op()
    original_op = migration.op
    migration.op = fake_op
    try:
        migration.downgrade()
    finally:
        migration.op = original_op

    assert fake_op.dropped_constraints == [("ck_llm_configurations_pricing_authorization", "llm_configurations")]
    assert fake_op.dropped_columns == [("llm_configurations", "pricing_authorization")]
