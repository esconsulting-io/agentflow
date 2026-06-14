"""Shared building blocks for warehouse SQL validators.

Per-warehouse validators add their own scope rules around this base: schema
gating, table allowlists, function allowlists, and warehouse-specific message
wording belong in the caller.

The dataclasses, statement-type tuples, and AST helpers here are the
truly shared pieces. Per-validator message wording is supplied by the
caller so each validator can keep its own user-facing copy.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from framework.utils.validation import require_int_range

DEFAULT_ROW_LIMIT = 1000
MAX_ROW_LIMIT = 10000

# Statement-type tuples shared by the warehouse validators' whitelist + nested-DML walks.
SELECT_LIKE_TYPES: tuple[type[exp.Expression], ...] = (  # type: ignore[reportPrivateImportUsage]
    exp.Select,
    # Set operations are read-only and analytically useful; they support the
    # same `limit` slot as Select.
    exp.Union,
    exp.Except,
    exp.Intersect,
)
ALLOWED_STATEMENT_TYPES: tuple[type[exp.Expression], ...] = (  # type: ignore[reportPrivateImportUsage]
    *SELECT_LIKE_TYPES,
    exp.Show,
    exp.Describe,
)

# Walked recursively after the top-level whitelist so DML hidden inside a CTE
# (e.g. ``WITH x AS (DELETE FROM t RETURNING id) SELECT * FROM x``) is rejected.
# ``Command`` is sqlglot's fallback for syntax it doesn't fully parse (CALL,
# GRANT, PUT, GET, EXECUTE IMMEDIATE); catching it nested as well as at
# top-level guards against future grammar additions. ``Into`` is the write
# surface that hides inside a read: ``SELECT ... INTO <table>`` parses as an
# otherwise read-only ``Select`` carrying a child ``into`` arg, which sqlglot
# would render back as ``CREATE TABLE ... AS SELECT``; the nested walk catches
# it before it can slip past as a read. (``COPY INTO`` parses as a top-level
# ``Copy`` node — never an ``ALLOWED_STATEMENT_TYPES`` member — so it is
# rejected by the statement whitelist, and a nested COPY is a sqlglot
# ``ParseError``; it needs no entry here.)
FORBIDDEN_NESTED_TYPES: tuple[type[exp.Expression], ...] = (  # type: ignore[reportPrivateImportUsage]
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Command,
    exp.Into,
)


@dataclass(slots=True)
class ValidationIssue:
    level: str  # "error" | "warning" | "info"
    code: str
    message: str


@dataclass(slots=True)
class ValidationResult:
    ok: bool
    repaired_sql: str
    issues: list[ValidationIssue] = field(default_factory=list)
    effective_limit: int | None = None
    """The LIMIT value that will actually run — either the user's explicit
    LIMIT or the auto-injected default. ``None`` for non-SELECT statements."""
    dialect: str | None = None
    """When set, included in :meth:`to_dict` output so downstream UIs can
    syntax-color the validated SQL."""

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "ok": self.ok,
            "repaired_sql": self.repaired_sql,
            "issues": [{"level": i.level, "code": i.code, "message": i.message} for i in self.issues],
            "effective_limit": self.effective_limit,
        }
        if self.dialect is not None:
            out["dialect"] = self.dialect
        return out


def parse_single_statement(sql: str, *, dialect: str) -> tuple[exp.Expression | None, ValidationIssue | None]:  # type: ignore[reportPrivateImportUsage]
    """Parse ``sql`` and ensure it contains exactly one statement.

    Returns ``(stmt, None)`` on success or ``(None, issue)`` on failure.
    Trailing ``;`` followed by a comment is tolerated — sqlglot emits a stray
    ``Semicolon`` token for that case which is not a second statement.
    """
    if not sql or not sql.strip():
        return None, ValidationIssue("error", "SYNTAX", "SQL is empty.")

    try:
        parsed = sqlglot.parse(sql, dialect=dialect)
    except ParseError as e:
        return None, ValidationIssue("error", "SYNTAX", f"Could not parse SQL: {e}")

    parsed = [stmt for stmt in parsed if stmt is not None and not isinstance(stmt, exp.Semicolon)]
    if not parsed:
        return None, ValidationIssue("error", "SYNTAX", "No parseable SQL statement found.")
    if len(parsed) > 1:
        return None, ValidationIssue(
            "error",
            "MULTI_STATEMENT",
            f"Expected a single statement, got {len(parsed)}. Submit one statement at a time.",
        )
    return parsed[0], None  # type: ignore[reportReturnType]


def check_statement_whitelist(
    stmt: exp.Expression,  # type: ignore[reportPrivateImportUsage]
    *,
    allowed_suffix: str,
) -> ValidationIssue | None:
    """Reject any statement whose top-level node isn't in the read-only whitelist.

    ``allowed_suffix`` is the warehouse-specific tail of the error message.
    """
    if isinstance(stmt, ALLOWED_STATEMENT_TYPES):
        return None
    return ValidationIssue(
        "error",
        "WRITE_BLOCKED",
        f"Statement type {type(stmt).__name__} is not allowed. "
        f"Only SELECT, WITH ... SELECT, {allowed_suffix} are permitted.",
    )


def check_no_nested_dml(
    stmt: exp.Expression,  # type: ignore[reportPrivateImportUsage]
    *,
    allowed_suffix: str,
) -> ValidationIssue | None:
    """Reject DML/DDL hidden inside CTE bodies or sub-queries.

    ``allowed_suffix`` mirrors :func:`check_statement_whitelist` — it lets
    each warehouse keep its own wording for the read-only forms.
    """
    nested = next((node for node in stmt.find_all(*FORBIDDEN_NESTED_TYPES) if node is not stmt), None)
    if nested is None:
        return None
    return ValidationIssue(
        "error",
        "WRITE_BLOCKED",
        f"DML/DDL ({type(nested).__name__}) found nested inside the statement. "
        f"Only read-only SELECT, WITH ... SELECT, {allowed_suffix} bodies are permitted.",
    )


def check_no_proc_in_from(
    stmt: exp.Expression,  # type: ignore[reportPrivateImportUsage]
    *,
    rationale: str,
) -> ValidationIssue | None:
    """Reject stored-proc / table-function invocations used as a FROM source.

    ``rationale`` is the warehouse-specific second sentence.
    """
    name = find_function_in_from(stmt)
    if name is None:
        return None
    return ValidationIssue(
        "error",
        "PROC_BLOCKED",
        f"Function call `{name}(...)` used as a FROM source. {rationale}",
    )


def find_function_in_from(stmt: exp.Expression) -> str | None:  # type: ignore[reportPrivateImportUsage]
    """Return the name of any unrecognised function used as a FROM source.

    sqlglot parses bare function calls in FROM as ``exp.Anonymous`` nodes
    (anything it doesn't recognise as a built-in function); any Anonymous
    that resolves to a FROM-source ancestor is treated as a user-defined
    call. Schema-qualified table-function calls (``TABLE(my_schema.proc())``)
    introduce an intermediate ``Dot`` node between the Anonymous and the
    ``TableFromRows`` parent, so the walk hops past ``Dot`` ancestors.
    """
    for anon in stmt.find_all(exp.Anonymous):
        node = anon.parent
        while isinstance(node, exp.Dot):
            node = node.parent
        if isinstance(node, (exp.Table, exp.TableFromRows)):
            return anon.name
    return None


def enforce_row_limit(
    stmt: exp.Expression,  # type: ignore[reportPrivateImportUsage]
    default_limit: int,
    issues: list[ValidationIssue],
    *,
    max_limit: int = MAX_ROW_LIMIT,
) -> None:
    """Bound the outer SELECT-like node's row count.

    A missing LIMIT gets ``default_limit`` appended (same as the historical
    ``inject_limit_if_missing``). An explicit user LIMIT is preserved as-is so
    long as it does not exceed ``MAX_ROW_LIMIT``. ``LIMIT ALL`` / ``LIMIT NULL``
    / ``FETCH FIRST ROWS ONLY`` are unbounded in Snowflake for our purposes and
    are rewritten to ``max_limit`` alongside explicit oversized counts.
    """
    require_int_range(max_limit, minimum=1, maximum=MAX_ROW_LIMIT, field_name="max_limit")
    require_int_range(default_limit, minimum=1, maximum=max_limit, field_name="default_limit")
    limit_node = stmt.args.get("limit")
    if limit_node is None:
        stmt.set("limit", exp.Limit(expression=exp.Literal.number(default_limit)))
        issues.append(
            ValidationIssue(
                "info",
                "LIMIT_INJECTED",
                f"No LIMIT clause found; appended LIMIT {default_limit}.",
            )
        )
        return

    current_limit = read_limit(stmt)
    if current_limit is not None and 0 <= current_limit <= max_limit:
        return

    _set_limit_value(limit_node, max_limit)
    issues.append(
        ValidationIssue(
            "warning",
            "LIMIT_CAPPED",
            f"Requested row limit was unbounded or above the hard cap; capped at {max_limit}.",
        )
    )


def read_limit(stmt: exp.Expression) -> int | None:  # type: ignore[reportPrivateImportUsage]
    """Pull the integer LIMIT off the outer node, if any — used to set a precise
    ``truncated`` flag in tool callers without re-parsing."""
    limit_node = stmt.args.get("limit")
    if limit_node is None:
        return None
    if isinstance(limit_node, exp.Fetch):
        expression = limit_node.args.get("count")
    else:
        expression = limit_node.expression if hasattr(limit_node, "expression") else None
    if expression is None or not isinstance(expression, exp.Literal):
        return None
    try:
        return int(expression.this)
    except (TypeError, ValueError):
        return None


def _set_limit_value(limit_node: exp.Expression, value: int) -> None:  # type: ignore[reportPrivateImportUsage]
    literal = exp.Literal.number(value)
    if isinstance(limit_node, exp.Fetch):
        limit_node.set("count", literal)
    else:
        limit_node.set("expression", literal)


def with_row_limit(sql: str, limit: int, *, dialect: str) -> str:
    """Return ``sql`` with its outer LIMIT replaced by ``limit``.

    Used by execute paths that probe with ``effective_limit + 1`` to detect exact
    truncation without over-reporting on an exactly-N-row result. The SQL must
    already carry a LIMIT (validators inject one for SELECT-like statements);
    callers only invoke this on the validator-repaired SQL.

    Raises ``ValueError`` if the parsed SQL has no outer LIMIT node to rewrite:
    the contract is to enforce a cap by replacing an existing LIMIT, so a missing
    LIMIT is a precondition violation. Returning the SQL unchanged would execute
    it uncapped and silently break the cap guarantee callers rely on.
    """
    stmt = sqlglot.parse_one(sql, dialect=dialect)
    limit_node = stmt.args.get("limit")
    if limit_node is None:
        raise ValueError(
            "with_row_limit requires SQL that already carries an outer LIMIT to rewrite; "
            "none was found in the parsed statement"
        )
    _set_limit_value(limit_node, limit)
    return stmt.sql(dialect=dialect)


def warn_on_select_star(
    stmt: exp.Expression,  # type: ignore[reportPrivateImportUsage]
    issues: list[ValidationIssue],
    *,
    message: str,
) -> None:
    """Walk every Select inside the statement; set ops nest two of them.

    ``message`` is the warehouse-specific warning copy.
    """
    for select in stmt.find_all(exp.Select):
        if any(isinstance(node, exp.Star) for node in select.expressions):
            issues.append(ValidationIssue("warning", "SELECT_STAR", message))
            return
