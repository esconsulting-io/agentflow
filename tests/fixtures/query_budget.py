"""Measure SQL and connection checkouts around one operation on an owned tenant engine."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlalchemy import Engine, event


@dataclass
class QueryBudget:
    statements: list[str] = field(default_factory=list)
    checkouts: int = 0


@contextmanager
def measure_queries(engine: Engine) -> Iterator[QueryBudget]:
    observed = QueryBudget()

    def record_statement(_connection, _cursor, statement, *_args):
        observed.statements.append(statement)

    def record_checkout(*_args):
        observed.checkouts += 1

    event.listen(engine, "before_cursor_execute", record_statement)
    event.listen(engine, "checkout", record_checkout)
    try:
        yield observed
    finally:
        event.remove(engine, "checkout", record_checkout)
        event.remove(engine, "before_cursor_execute", record_statement)
