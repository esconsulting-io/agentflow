from app.endpoints.usage import (
    _USAGE_ROWS_CTE,
    _csv_safe_cell,
    _failed_tool_call_case,
    _sub_agent_calls_cte,
    _tool_call_rows_cte,
    _usage_rows_by_agent_select,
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


def test_usage_rows_by_agent_select_prefers_conversation_agent() -> None:
    sql = _usage_rows_by_agent_select("COUNT(*) AS requests", "requests DESC")

    assert "LEFT JOIN conversations c ON c.id = usage_rows.conversation_id" in sql
    assert "LEFT JOIN agents agent ON agent.id = COALESCE(c.agent_id, usage_rows.agent_id)" in sql
    assert "COALESCE(c.agent_id, usage_rows.agent_id) AS agent_id" in sql
    assert "GROUP BY" in sql
    assert "COALESCE(c.agent_id, usage_rows.agent_id, usage_rows.agent_name, 'unattributed')" in sql


def test_usage_rows_cte_uses_conversation_owner_user_id() -> None:
    assert "c.owner_user_id AS user_id" in _USAGE_ROWS_CTE
    assert "c.user_id" not in _USAGE_ROWS_CTE


def test_csv_safe_cell_neutralizes_formula_prefixes() -> None:
    assert _csv_safe_cell("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"
    assert _csv_safe_cell("  @SUM(A1:A2)") == "'  @SUM(A1:A2)"
    assert _csv_safe_cell("plain text") == "plain text"
    assert _csv_safe_cell(42) == 42
