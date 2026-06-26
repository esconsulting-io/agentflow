import pytest

from app.endpoints.usage import (
    _USAGE_ROWS_CTE,
    _csv_safe_cell,
    _failed_tool_call_case,
    _sub_agent_calls_cte,
    _tool_call_rows_cte,
    _usage_rows_by_agent_select,
    _usage_user_id,
)
from framework.database.migration_models import ConversationPart


def test_failed_tool_call_case_uses_status_only() -> None:
    sql = _failed_tool_call_case()

    assert "COALESCE(status, '') IN ('failed', 'cancelled')" in sql
    assert "error_info" not in sql


def test_failed_tool_call_case_applies_table_alias() -> None:
    sql = _failed_tool_call_case("cp")

    assert "COALESCE(cp.status, '') IN ('failed', 'cancelled')" in sql
    assert "error_info" not in sql


def test_conversation_part_error_info_persists_none_as_sql_null() -> None:
    assert ConversationPart.error_info.type.none_as_null is True


def test_sub_agent_calls_cte_does_not_select_error_info() -> None:
    assert "error_info" not in _sub_agent_calls_cte()


def test_tool_call_rows_cte_uses_duration_fallback() -> None:
    sql = _tool_call_rows_cte()

    assert "duration_ms::double precision" in sql
    assert "completed_at - started_at" in sql


def test_usage_rows_by_agent_select_resolves_conversation_then_id_then_name() -> None:
    sql = _usage_rows_by_agent_select("COUNT(*) AS requests", "requests DESC")

    assert "LEFT JOIN conversations c ON c.id = usage_rows.conversation_id" in sql
    # Explicit row attribution wins, then the id of the same-named agent for
    # rows that only resolved an agent name. The owning conversation's agent is
    # only a fallback when no explicit id/name attribution was recorded.
    assert "WHEN usage_rows.agent_id IS NOT NULL THEN usage_rows.agent_id" in sql
    assert "WHEN named_agent.id IS NOT NULL THEN named_agent.id" in sql
    assert "WHEN usage_rows.agent_name IS NOT NULL THEN NULL" in sql
    assert "ELSE c.agent_id" in sql
    assert "lower(named_agent.name) = usage_rows.agent_name_lookup_key" in sql
    assert "resolved_agent.id AS agent_id" in sql
    assert "LEFT JOIN agents agent ON agent.id = resolved_agent.id" in sql
    assert "GROUP BY" in sql
    assert "COALESCE(resolved_agent.id, usage_rows.agent_name, 'unattributed')" in sql


def test_usage_rows_by_agent_select_excludes_embedding_operations() -> None:
    sql = _usage_rows_by_agent_select("COUNT(*) AS requests", "requests DESC")

    assert "WHERE NOT usage_rows.is_embedding" in sql


def test_usage_rows_cte_flags_embedding_operations() -> None:
    assert "COALESCE(metadata ->> 'operation', '') = 'embedding' AS is_embedding" in _USAGE_ROWS_CTE
    assert "FALSE AS is_embedding" not in _USAGE_ROWS_CTE


def test_usage_rows_cte_exposes_case_insensitive_agent_name_lookup_key() -> None:
    assert "lower(agent_name) AS agent_name_lookup_key" in _USAGE_ROWS_CTE
    assert "lower(a.name) AS agent_name_lookup_key" not in _USAGE_ROWS_CTE


def test_usage_rows_cte_uses_recorded_usage_user_id() -> None:
    assert "user_id" in _USAGE_ROWS_CTE
    assert "c.owner_user_id AS user_id" not in _USAGE_ROWS_CTE
    assert "c.user_id" not in _USAGE_ROWS_CTE


def test_usage_user_id_preserves_exact_recorded_value() -> None:
    assert _usage_user_id(None) is None
    assert _usage_user_id("") is None
    assert _usage_user_id("auth0|alice") == "auth0|alice"
    assert _usage_user_id(" auth0|alice ") == " auth0|alice "


def test_usage_user_id_rejects_non_string_values() -> None:
    with pytest.raises(TypeError, match="usage user_id must be str or None"):
        _usage_user_id(123)


def test_csv_safe_cell_neutralizes_formula_prefixes() -> None:
    assert _csv_safe_cell("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"
    assert _csv_safe_cell("  @SUM(A1:A2)") == "'  @SUM(A1:A2)"
    assert _csv_safe_cell("plain text") == "plain text"
    assert _csv_safe_cell(42) == 42
