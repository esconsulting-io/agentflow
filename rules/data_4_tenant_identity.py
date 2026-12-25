"""DATA-4: a tenant database is the tenant, so tenant identity is provenance only, never a lookup key.

Two rules (docs/architecture.md, "Tenant identity stored as data"):

- ``DATA-4/tenant-column``: every ``tenant``, ``tenant_id``, ``tenant_name`` or ``*_tenant*`` column declared in the
  tenant schema (``migration_models.py``, ``sql_managed_schema.py``) is listed in ``PROVENANCE`` with a declared
  case. An unlisted column is routing-by-data: drop it.
- ``DATA-4/tenant-filter``: a SQL filter on a tenant identity column, in a raw SQL string
  (``WHERE tenant_id = :tenant_id``, ``AND metadata->>'tenant_id' = ...``) or as a SQLAlchemy comparison
  (``Model.tenant_id == x``, ``table.c.tenant_name == x``, ``Model.json_col["tenant_id"].astext == x``,
  ``filter_by(tenant_id=x)``). The database already selects the tenant, so the filter is redundant at best. At
  worst it hides rows whose label differs from the database name after a restore or rename.

``DATA-4/tenant-identity`` in ``scripts/check_schema_conventions.py`` is the older, shrink-only column baseline with no
notion of provenance; ``DATA-4/tenant-column`` supersedes it once that script is folded into the rules engine.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from functools import cache
from pathlib import Path
import re

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Finding, Rule, Script, SourceFile, Visitor
from rules.engine.repo import Repo

_COLUMN_ID = "DATA-4/tenant-column"
_FILTER_ID = "DATA-4/tenant-filter"

MODEL_FILES = ("agentflow_core/database/migration_models.py", "agentflow_core/database/sql_managed_schema.py")

_TENANT_COLUMN = re.compile(r"^(?:[a-z0-9]+_)*tenant(?:_id|_name)?$")

CASES: dict[str, str] = {
    "usage-ledger": "usage ledger or rollup reconciled against installation-control records keyed by tenant",
    "evidence": "immutable provider or session evidence that records the tenant it was issued for",
    "funder-accounting": "funder budget authority or ledger reconciled with installation-control billing scopes",
    "audit": "immutable audit trail that must keep the tenant it was written under",
    "host-directory": "host-owned directory naming another tenant; core never routes or selects rows by it",
    "external-tenant": "another system's tenant identifier (for example a Microsoft Entra tenant), not AgentFlow's",
}

# Each column the tenant schema may carry, with the case that allows it. Everything else is routing-by-data.
PROVENANCE: dict[str, str] = {
    "admin_audit_events.tenant_name": "audit",
    "budget_change_audit.tenant_name": "audit",
    "budget_funding_provider.tenant_name": "funder-accounting",
    "funder_authorities.tenant_name": "funder-accounting",
    "funder_enrollment_requests.tenant_name": "funder-accounting",
    "historical_exposure_exclusions.tenant_name": "funder-accounting",
    "historical_exposure_holds.tenant_name": "funder-accounting",
    "llm_usage_events.tenant_name": "usage-ledger",
    "persistence_outbox_llm_usage.usage_tenant_name": "usage-ledger",
    "provider_attempt_evidence.tenant_name": "evidence",
    "runtime_session_snapshots.tenant_name": "evidence",
    "teams_bots.microsoft_tenant_id": "external-tenant",
    "tenant_mappings.agentflow_tenant": "host-directory",
    "tenant_month_spend.tenant_name": "usage-ledger",
    "usage_summary_daily.tenant_name": "usage-ledger",
    "usage_summary_dirty.tenant_name": "usage-ledger",
    "usage_summary_hour_state.tenant_name": "usage-ledger",
    "usage_summary_hourly.tenant_name": "usage-ledger",
    "usage_summary_state.tenant_name": "usage-ledger",
}
_UNDECLARED = sorted({case for case in PROVENANCE.values() if case not in CASES})
if _UNDECLARED:  # pragma: no cover - guards edits to this file
    raise ValueError(f"PROVENANCE names undeclared cases: {_UNDECLARED}")

_COLUMN_CALLS = frozenset({"Column", "mapped_column"})


def _str_arg(call: ast.Call, index: int = 0) -> str | None:
    if len(call.args) > index:
        node = call.args[index]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
    return None


def _class_table(node: ast.ClassDef) -> str | None:
    for statement in node.body:
        if (
            isinstance(statement, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in statement.targets)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            return statement.value.value
    return None


def declared_columns(tree: ast.Module) -> Iterator[tuple[str, str, int]]:
    """``(table, column, line)`` for every column declared by a mapped class or an ``sa.Table(...)`` call."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            table = _class_table(node)
            if table is None:
                continue
            for statement in node.body:
                target: ast.expr | None = None
                value: ast.expr | None = None
                if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                    target, value = statement.targets[0], statement.value
                elif isinstance(statement, ast.AnnAssign):
                    target, value = statement.target, statement.value
                if not (isinstance(target, ast.Name) and isinstance(value, ast.Call)):
                    continue
                if call_name(value.func) not in _COLUMN_CALLS:
                    continue
                yield table, _str_arg(value) or target.id, statement.lineno
        elif isinstance(node, ast.Call) and call_name(node.func) == "Table":
            table = _str_arg(node)
            if table is None:
                continue
            for argument in node.args[1:]:
                if isinstance(argument, ast.Call) and call_name(argument.func) in _COLUMN_CALLS:
                    column = _str_arg(argument)
                    if column is not None:
                        yield table, column, argument.lineno


def check_columns(repo: Repo) -> Iterator[Finding]:
    for path in MODEL_FILES:
        for table, column, line in declared_columns(repo.source(path).tree):
            key = f"{table}.{column}"
            if _TENANT_COLUMN.match(column) and key not in PROVENANCE:
                yield Finding(_COLUMN_ID, path, line, f"{key} stores tenant identity as data", key=key)


# --------------------------------------------------------------------------------------------- filters

_TENANT_FIELDS = frozenset({"tenant_id", "tenant_name", "usage_tenant_name"})
_ROOT = Path(__file__).resolve().parents[1]


@cache
def _schema() -> tuple[dict[str, str], dict[str, frozenset[str]]]:
    """``({ORM class or Table variable: table}, {tenant column: tables declaring it})`` from the model files."""
    owners: dict[str, str] = {}
    tables_by_column: dict[str, set[str]] = {}
    for path in MODEL_FILES:
        tree = ast.parse((_ROOT / path).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and (table := _class_table(node)) is not None:
                owners[node.name] = table
            elif (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and call_name(node.value.func) == "Table"
                and (table := _str_arg(node.value)) is not None
            ):
                owners.update({t.id: table for t in node.targets if isinstance(t, ast.Name)})
        for table, column, _line in declared_columns(tree):
            if column in _TENANT_FIELDS:
                tables_by_column.setdefault(column, set()).add(table)
    for key in PROVENANCE:  # a provenance table created by raw DDL is still a candidate for its column
        table, column = key.split(".", 1)
        tables_by_column.setdefault(column, set()).add(table)
    return owners, {column: frozenset(tables) for column, tables in tables_by_column.items()}


def _is_provenance(tables: frozenset[str] | set[str], column: str) -> bool:
    return bool(tables) and all(f"{table}.{column}" in PROVENANCE for table in tables)


_SQL_KEYWORDS = frozenset(
    {
        "where",
        "on",
        "set",
        "join",
        "left",
        "right",
        "inner",
        "outer",
        "cross",
        "using",
        "group",
        "order",
        "limit",
        "values",
        "select",
        "returning",
        "as",
        "and",
        "or",
        "for",
        "lateral",
        "natural",
        "full",
        "union",
        "having",
        "of",
    }
)
_SQL_TABLE = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+([a-z_][a-z0-9_]*)(?:\s+(?:AS\s+)?([a-z_][a-z0-9_]*))?", re.I)
_SQL_JSON_KEY = r"(?:[a-z_][a-z0-9_]*\.)?[a-z_]+\s*->>?\s*'tenant_(?:id|name)'"
_SQL_FILTER = re.compile(
    rf"\b(?:WHERE|AND|OR|ON)\s+\(?\s*(?:COALESCE\(\s*)?(?:(?P<json>{_SQL_JSON_KEY})|(?:(?P<alias>[a-z_][a-z0-9_]*)\.)?"
    r"(?P<column>(?:usage_)?tenant_(?:id|name))\b)[^=<>!\n]{0,12}"
    r"(?:=|<>|!=|\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b)",
    re.IGNORECASE,
)


def _sql_tables(sql: str) -> tuple[dict[str, str], set[str]]:
    aliases: dict[str, str] = {}
    tables: set[str] = set()
    for match in _SQL_TABLE.finditer(sql):
        table = match.group(1).lower()
        if table in _SQL_KEYWORDS:  # ``FOR UPDATE OF p`` names an alias, not a table
            continue
        tables.add(table)
        aliases.setdefault(table, table)
        alias = (match.group(2) or "").lower()
        if alias and alias not in _SQL_KEYWORDS:
            aliases.setdefault(alias, table)
    return aliases, tables


def _sql_filters(sql: str) -> Iterator[tuple[int, str]]:
    """Offsets and text of filters in ``sql`` whose column is not provenance of every table it can name."""
    _owners, tables_by_column = _schema()
    aliases, tables = _sql_tables(sql)
    for match in _SQL_FILTER.finditer(sql):
        column = (match.group("column") or "").lower()
        if column:
            alias = (match.group("alias") or "").lower()
            if alias:
                candidates = {aliases[alias]} if alias in aliases else set()
            else:
                candidates = tables & tables_by_column.get(column, frozenset())
            if _is_provenance(candidates, column):
                continue
        yield match.start(), match.group(0).strip()[:60]


def _sql_column(node: ast.expr, local_tables: dict[str, str]) -> tuple[str, str | None] | None:
    """``(column, table or None)`` for ``Model.tenant_id``, ``table.c.tenant_id`` or ``Model.json["tenant_id"].astext``.

    ``obj.tenant_id`` on a lowercase name is an in-memory value, not SQL.
    """
    owners, _tables_by_column = _schema()
    if isinstance(node, ast.Attribute) and node.attr in _TENANT_FIELDS:
        owner = node.value
        if isinstance(owner, ast.Attribute) and owner.attr == "c":
            name = ast.unparse(owner.value)
            return node.attr, local_tables.get(name) or owners.get(name)
        if isinstance(owner, ast.Name) and owner.id[:1].isupper():
            return node.attr, owners.get(owner.id)
        return None
    # A JSON key is a SQL expression only once it is cast (``.astext``); ``payload["tenant_id"]`` is a Python dict.
    if (
        isinstance(node, ast.Attribute)
        and node.attr in {"astext", "as_string"}
        and isinstance(node.value, ast.Subscript)
    ):
        key = node.value.slice
        if isinstance(key, ast.Constant) and key.value in {"tenant_id", "tenant_name"}:
            return "json", None
    return None


def check_filters(file: SourceFile) -> Iterator[tuple[int, str]]:
    local_tables = {
        target.id: table
        for node in file.of(ast.Assign)
        if isinstance(node.value, ast.Call)
        and call_name(node.value.func) == "Table"
        and (table := _str_arg(node.value)) is not None
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    # An f-string is read whole, so an alias bound in one literal part resolves a filter in another.
    in_fstring = {id(part) for joined in file.of(ast.JoinedStr) for part in joined.values}
    for node in (*file.of(ast.JoinedStr), *file.of(ast.Constant)):
        if id(node) in in_fstring:
            continue
        if isinstance(node, ast.JoinedStr):
            sql = "".join(
                part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "?"
                for part in node.values
            )
        elif isinstance(node.value, str):
            sql = node.value
        else:
            continue
        if "tenant" in sql:
            for offset, text in _sql_filters(sql):
                yield node.lineno + sql.count("\n", 0, offset), f"SQL filter on tenant identity: {text}"
    for node in file.of(ast.Compare):
        if not all(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops):
            continue
        for side in (node.left, *node.comparators):
            found = _sql_column(side, local_tables)
            if found is not None and not _is_provenance({found[1]} if found[1] else set(), found[0]):
                yield node.lineno, f"SQLAlchemy filter on tenant identity: {ast.unparse(node)[:60]}"
                break
    for node in file.of(ast.Call):
        if call_name(node.func) == "filter_by" and any(kw.arg in _TENANT_FIELDS for kw in node.keywords):
            yield node.lineno, "filter_by(...) on tenant identity"


_RATIONALE = (
    "The database name is the tenant (docs/architecture.md section 3). A tenant column that selects rows duplicates "
    "that routing. After a restore or clone under a new name, every row keeps the old label and stops matching, so "
    "scheduled jobs, batch jobs and fences silently disappear."
)

RULES = [
    Rule(
        id=_COLUMN_ID,
        title="tenant identity column in the tenant schema outside the provenance allowlist",
        detector=Script(check_columns),
        mode="block",
        fix=(
            "Drop the column: the tenant database is the tenant. If the row really is provenance (ledger, evidence, "
            "audit) that leaves this database, add it to PROVENANCE in rules/data_4_tenant_identity.py with one of "
            "its cases, and never filter on it."
        ),
        example="agentflow_core/database/migration_models.py:5492",
        rationale=_RATIONALE,
    ),
    Rule(
        id=_FILTER_ID,
        title="SQL filter on a tenant identity column inside a tenant database",
        detector=Visitor(check_filters),
        mode="block",
        scope=PRODUCTION.but(exclude=list(MODEL_FILES)),
        fix=(
            "Delete the predicate: the session is already bound to the tenant's database. Keep a tenant check only "
            "where a value from outside the database (a token, a job payload) must match, and compare it with "
            "current_database() or get_current_tenant(), not with a stored column."
        ),
        example="agentflow_core/tools/sandbox/credential_policy.py:174",
        rationale=_RATIONALE,
        fixtures="data_4_tenant_filter",
    ),
]
