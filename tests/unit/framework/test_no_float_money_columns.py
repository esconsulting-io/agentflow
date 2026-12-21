"""DATA-6: money is exact. No table column stores a binary float unless it is listed here as not money (CQ-037).

``DATA-6/float-money`` keys on column names (``cost|usd|price|charge``); this gate keys on the type, so a float column
named ``amount`` or ``spend`` cannot slip through. A new floating-point column needs an entry with the reason it is not
money; money is ``sa.Numeric()`` (see docs/llm-spend.md).
"""

from __future__ import annotations

import sqlalchemy as sa

from agentflow_core.migrations import schema_contract

# table.column -> why a binary float is right for it.
NOT_MONEY_FLOAT_COLUMNS: dict[str, str] = {
    "llm_parameter_receipts.temperature": "provider sampling parameter, sent to the provider as a float",
    "llm_parameter_receipts.top_p": "provider sampling parameter, sent to the provider as a float",
    "llm_parameter_receipts.frequency_penalty": "provider sampling parameter, sent to the provider as a float",
    "llm_parameter_receipts.presence_penalty": "provider sampling parameter, sent to the provider as a float",
}


def _float_columns() -> set[str]:
    metadata = schema_contract.load_target_metadata()
    return {
        f"{table.name}.{column.name}"
        for table in metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, sa.Float)  # Double, DOUBLE_PRECISION and REAL subclass Float
    }


def test_every_float_column_is_declared_not_money() -> None:
    undeclared = sorted(_float_columns() - set(NOT_MONEY_FLOAT_COLUMNS))
    assert not undeclared, (
        f"floating-point columns that are not declared non-money: {undeclared}. Money is sa.Numeric(); "
        "if the column really is not money, add it to NOT_MONEY_FLOAT_COLUMNS with the reason."
    )


def test_the_allowlist_has_no_stale_entries() -> None:
    stale = sorted(set(NOT_MONEY_FLOAT_COLUMNS) - _float_columns())
    assert not stale, f"NOT_MONEY_FLOAT_COLUMNS names columns that are no longer floats: {stale}"


def test_execution_metric_cost_is_exact() -> None:
    column = schema_contract.load_target_metadata().tables["execution_metrics"].c.total_cost
    assert isinstance(column.type, sa.Numeric) and not isinstance(column.type, sa.Float)
