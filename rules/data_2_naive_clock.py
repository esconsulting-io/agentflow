"""DATA-2/naive-clock: a UTC-naive clock value is written to or compared with a timestamp column.

Every naive ``DateTime`` column is a TIMESTAMP WITHOUT TIME ZONE that the code must feed with UTC-naive values
(``utc_now_naive()``, ``as_utc_naive()``, ``database_clock.now_naive()``). ``DATA-2/naive-timestamp`` in
``verification/rules_baseline.json`` lists those columns; as each table converts to timestamptz its callers switch
to aware values and this count falls. The rule ends when both counts reach 0 and the naive helpers are deleted.
"""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_NAIVE_HELPERS = frozenset({"utc_now_naive", "as_utc_naive", "now_naive"})
_OWNERS = frozenset({"agentflow_core/utils/datetime_utils.py", "agentflow_core/database/clock.py"})


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) in _NAIVE_HELPERS:
            yield node.lineno, f"{ast.unparse(node.func)}(...)"
    if file.path not in _OWNERS:
        for definition in (*file.of(ast.FunctionDef), *file.of(ast.AsyncFunctionDef)):
            if definition.name in _NAIVE_HELPERS:
                yield definition.lineno, f"second definition of {definition.name}"


RULE = Rule(
    id="DATA-2/naive-clock",
    title="UTC-naive clock helper",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION.but(exclude=sorted(_OWNERS)),
    fix=(
        "Store timestamptz (sa.DateTime(timezone=True)) and bind aware UTC values: `utc_now_aware()` / "
        "`as_utc_aware()` from agentflow_core.utils.datetime_utils. The naive helpers exist only for the columns still "
        "listed under DATA-2/naive-timestamp in verification/rules_baseline.json; never define another."
    ),
    example="agentflow_core/workers/outbox_handlers.py:216",
    rationale=(
        "Naive and aware datetimes raise TypeError when compared, and asyncpg encodes a naive value bound to "
        "timestamptz in the client's local zone, so mixing the two stores the wrong instant on a non-UTC host."
    ),
)
