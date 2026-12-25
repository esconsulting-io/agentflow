from __future__ import annotations

import pytest

from agentflow_core.database._postgresql_helpers import (
    _escape_like_pattern,
    _validate_agent_name,
    _validate_optional_scope_filter,
    _validate_positive_query_limit,
)
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.execution_metric_store import ExecutionMetricStore
from agentflow_core.database.postgresql import PostgreSQLSessionPool


def test_validate_agent_name_preserves_exact_valid_name() -> None:
    assert _validate_agent_name("Sales Agent") == "Sales Agent"


@pytest.mark.parametrize("value", [" Sales Agent", "Sales Agent ", "", 123, None])
def test_validate_agent_name_rejects_non_exact_names(value: object) -> None:
    with pytest.raises(ValueError, match="Agent name"):
        _validate_agent_name(value)


def test_postgresql_helper_reexports_preserve_legacy_imports() -> None:
    assert _validate_optional_scope_filter("auth0|user", "user_id") == "auth0|user"
    assert _escape_like_pattern("a%b_c") == r"a\%b\_c"
    assert _validate_positive_query_limit("lookup", 5) == 5


def test_execution_metric_method_remains_bound_after_split() -> None:
    db = PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql://test",
        )
    )

    store = ExecutionMetricStore(db)
    assert store.db is db
    assert not isinstance(ExecutionMetricStore.__dict__["create_execution_metric"], staticmethod)
    assert store.create_execution_metric.__self__ is store
