"""Every closed vocabulary is CHECKed in the schema, and each list matches the code that writes it (CQ-035, DATA-1)."""

from __future__ import annotations

import re
from typing import get_args

import sqlalchemy as sa

from framework.budget.policy import CounterKind
from framework.connections.store import ConnectionOwnerKind
from framework.database import closed_vocabularies as vocab
from framework.database.migration_models import Base
from framework.identity.principal import PrincipalKind
from framework.models.enums import ExecutionType
from framework.plugins.contracts import PrincipalType
from framework.plugins.registry import SCOPED_RESOURCE_STRATEGIES

_IN_LIST = re.compile(r"\b(?P<column>[a-z_]+) IN \((?P<values>[^)]*)\)")


def _checked_values(table: sa.Table, column: str) -> set[tuple[str, ...]]:
    texts = [str(c.sqltext) for c in table.constraints if isinstance(c, sa.CheckConstraint)]
    texts += [str(c.sqltext) for col in table.columns for c in col.constraints if isinstance(c, sa.CheckConstraint)]
    found: set[tuple[str, ...]] = set()
    for text in texts:
        for match in _IN_LIST.finditer(text):
            if match["column"] == column:
                found.add(tuple(value.strip().strip("'") for value in match["values"].split(",")))
    return found


def test_every_closed_vocabulary_column_is_checked_against_exactly_its_values() -> None:
    for (table_name, column), values in vocab.CLOSED_VOCABULARY_COLUMNS.items():
        table = Base.metadata.tables[table_name]
        assert values in _checked_values(table, column), f"{table_name}.{column} has no CHECK over {values}"


def test_vocabularies_match_the_code_that_writes_them() -> None:
    assert get_args(PrincipalKind) == vocab.USAGE_PRINCIPAL_TYPE_VALUES
    assert get_args(PrincipalType) == vocab.AUDIT_ACTOR_PRINCIPAL_TYPE_VALUES
    assert get_args(CounterKind) == vocab.BUDGET_COUNTER_KIND_VALUES
    assert get_args(ConnectionOwnerKind) == vocab.CONNECTION_OWNER_KIND_VALUES
    assert tuple(member.value for member in ExecutionType) == vocab.EXECUTION_TYPE_VALUES
    assert set(vocab.SCOPED_RESOURCE_TYPE_VALUES) == set(SCOPED_RESOURCE_STRATEGIES)


def test_in_check_quotes_values_and_admits_null_only_when_asked() -> None:
    assert vocab.in_check("status", ("a", "b")) == "status IN ('a', 'b')"
    assert vocab.in_check("status", ("a",), nullable=True) == "status IS NULL OR status IN ('a')"
