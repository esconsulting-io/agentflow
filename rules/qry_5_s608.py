"""QRY-5/S608: SQL text built from runtime values (ruff S608).

``SAFE_SQL_CASES`` are the reviewed reasons a formatted SQL string carries no runtime value. QRY-5/formatted-sql (the
shapes S608's keyword match misses) declares the same cases.
"""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

SAFE_SQL_CASES = {
    "module-constant": (
        "only module- or class-level constants are interpolated, and each is built from literals or a fixed in-code "
        "set of values (status lists, column lists, SQL fragments); no argument or row value reaches the text"
    ),
    "literal-fragment": (
        "the interpolated text is a SQL literal chosen or joined in the same function (by a bool or None check, a "
        "fixed local list of clauses or a fixed local map); every runtime value binds as a parameter"
    ),
    "sql-builder": (
        "the interpolated text comes from an in-code SQL builder: a helper that returns fixed SQL for literal "
        "arguments (a table alias, a flag), or a private builder whose every caller passes literal SQL; runtime "
        "values bind as parameters"
    ),
    "fixed-identifier": (
        "table or column identifiers come from a closed in-code allowlist (literal tuples, a fixed map, ORM column "
        "or model field names) or are checked against one (or by require_sql_identifiers / quote_identifier) "
        "before interpolation"
    ),
    "bind-placeholder": (
        "only generated bind-parameter names or positions ($N, :key_N), generated CTE names or int indexes are "
        "interpolated; the values themselves bind"
    ),
    "not-sql": "the formatted string is not SQL (prompt or schema text that happens to contain SQL keywords)",
}

RULE = Rule(
    id="QRY-5/S608",
    title="SQL text built from runtime values",
    mode="block",
    detector=Ruff("S608"),
    waiver_cases=SAFE_SQL_CASES,
    fix=(
        "Make every runtime value a bind parameter (text(...) with :name params). Interpolate identifiers only from "
        "a closed allowlist checked at the site. A site that is safe names its case: "
        "`# noqa: S608  # QRY-5[<case>]: <reason>`."
    ),
    example="agentflow_core/knowledge/vectordb/pgvector_db.py:135",
    rationale="String-built SQL is an injection risk and defeats plan caching; bind parameters are neither.",
)
