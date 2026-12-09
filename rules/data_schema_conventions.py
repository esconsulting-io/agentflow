"""DATA-1 to DATA-6: schema conventions over ``Base.metadata`` (was ``scripts/check_schema_conventions.py``).

Every rule names the columns that break it as ``table.column``, the baseline key in
``verification/rules_baseline.json``. Existing offenders are ratcheted there (shrink-only); a column without an entry
fails, so new tables and columns follow the conventions while existing ones are fixed by their owners.

- ``DATA-1/closed-vocabulary``: a string column named ``*status|*type|*kind|*mode|*phase|*role|*scope`` has an
  ``IN (...)`` (or ``= ANY``) CHECK naming it, a SQL enum type, or ``info={"open_vocabulary": True}`` when
  extensions may add values.
- ``DATA-2/naive-timestamp``: every ``DateTime`` is ``timezone=True`` (timestamptz).
- ``DATA-3/plain-json``: JSON columns are ``JSONB``, never plain ``JSON``.
- ``DATA-4/tenant-identity``: a tenant DB holds one tenant, so ``tenant_id``/``tenant_name`` columns are
  provenance only, never needed to find a row.
- ``DATA-5/fk-or-exempt``: a column ``<entity>_id`` whose entity names a table here has a ``ForeignKey`` or
  ``info={"fk_exempt": "<case>: <reason>"}`` naming one of the declared ``FK_EXEMPT_CASES``.
- ``DATA-5/lifecycle-flag``: no new ``is_active``/``is_deleted``/``deleted_at``; soft delete is ``archived_at``. A
  flag that is not lifecycle state declares ``info={"lifecycle_exempt": "<case>: <reason>"}`` naming one of the
  declared ``LIFECYCLE_EXEMPT_CASES``.
- ``DATA-6/float-money``: columns matching ``cost|usd|price|charge`` are exact ``Numeric``, never ``Float``.

Exemptions are declared on the column itself (``info=``), never as comments, so these rules take no waivers.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import re
import sys
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import MetaData

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_CLOSED_VOCABULARY_NAME = re.compile(r"(?:^|_)(?:status|type|kind|mode|phase|role|scope)$")
_MONEY_NAME = re.compile(r"cost|usd|price|charge")
_ENTITY_ID = re.compile(r"(?P<entity>[a-z][a-z0-9_]*)_id")
_TENANT_IDENTITY = frozenset({"tenant_id", "tenant_name"})
_LIFECYCLE_FLAGS = frozenset({"is_active", "is_deleted", "deleted_at"})

# The only reasons an internal ``<entity>_id`` may skip its FK. An exemption reads ``"<case>: <reason>"``.
FK_EXEMPT_CASES: dict[str, str] = {
    "evidence": "an append-only ledger, receipt or evaluation row that must outlive the row it names",
    "runtime-identity": "a runtime agent identity, which may be a code-defined config id or name, not an agents row",
    "backfill-state": "one-time migration bookkeeping that records ids as they were before the migration",
}
LIFECYCLE_EXEMPT_CASES: dict[str, str] = {
    "operational-toggle": "an on/off switch an operator sets and clears again; the row is not being retired",
}
_EXEMPT_CASE = re.compile(r"(?P<case>[a-z-]+):\s*\S")

# What the metadata is built from: the model modules and the schema contract.
SCOPE = Scope(include=("framework/**", "migrations/schema_contract.py"))
EXAMPLE = "framework/database/migration_models.py"


def _check_texts(table: sa.Table) -> list[str]:
    texts = [str(c.sqltext) for c in table.constraints if isinstance(c, sa.CheckConstraint)]
    for column in table.columns:
        texts.extend(str(c.sqltext) for c in column.constraints if isinstance(c, sa.CheckConstraint))
    return texts


def _closed_vocabulary(table: sa.Table, column: sa.Column) -> bool:
    if not _CLOSED_VOCABULARY_NAME.search(column.name):
        return True
    if isinstance(column.type, sa.Enum) or not isinstance(column.type, sa.String):
        return True
    if column.info.get("open_vocabulary") is True:
        return True
    named = re.compile(rf"\b{re.escape(column.name)}\b[\s)]*(?:IN\s*\(|=\s*ANY\b)", re.IGNORECASE)
    return any(named.search(text) for text in _check_texts(table))


def _aware_timestamp(_table: sa.Table, column: sa.Column) -> bool:
    return not isinstance(column.type, sa.DateTime) or bool(column.type.timezone)


def _not_plain_json(_table: sa.Table, column: sa.Column) -> bool:
    return not isinstance(column.type, sa.JSON) or isinstance(column.type, postgresql.JSONB)


def _no_tenant_identity(_table: sa.Table, column: sa.Column) -> bool:
    return column.name not in _TENANT_IDENTITY


def _referenced_table(entity: str, tables: frozenset[str]) -> str | None:
    candidates = [entity, f"{entity}s", f"{entity}es"]
    if entity.endswith("y"):
        candidates.append(f"{entity[:-1]}ies")
    return next((name for name in candidates if name in tables), None)


def _fk_or_exempt(table: sa.Table, column: sa.Column) -> bool:
    match = _ENTITY_ID.fullmatch(column.name)
    if match is None or column.foreign_keys:
        return True
    exempt = column.info.get("fk_exempt")
    if isinstance(exempt, str) and (case := _EXEMPT_CASE.match(exempt)) and case["case"] in FK_EXEMPT_CASES:
        return True
    tables = frozenset(other.name for other in (table.metadata.tables.values() if table.metadata else ()))
    return _referenced_table(match["entity"], tables) is None


def _no_lifecycle_flag(_table: sa.Table, column: sa.Column) -> bool:
    if column.name not in _LIFECYCLE_FLAGS:
        return True
    exempt = column.info.get("lifecycle_exempt")
    return (
        isinstance(exempt, str) and bool(case := _EXEMPT_CASE.match(exempt)) and case["case"] in LIFECYCLE_EXEMPT_CASES
    )


def _exact_money(_table: sa.Table, column: sa.Column) -> bool:
    return not _MONEY_NAME.search(column.name) or not isinstance(
        column.type, (sa.Float, sa.REAL, postgresql.DOUBLE_PRECISION)
    )


Check = Callable[[sa.Table, sa.Column], bool]


def violations(metadata: MetaData, holds: Check) -> list[str]:
    """The sorted ``table.column`` names for which ``holds`` is false."""
    return sorted(
        f"{table.name}.{column.name}"
        for table in metadata.tables.values()
        for column in table.columns
        if not holds(table, column)
    )


_METADATA: dict[str, MetaData] = {}


def load_metadata(repo: Repo) -> MetaData:
    """``Base.metadata`` plus the schema contract, imported from ``repo`` (once per process)."""
    root = str(repo.root)
    if root not in _METADATA:
        if root not in sys.path:
            sys.path.insert(0, root)
        from migrations import schema_contract  # noqa: PLC0415  # LAYER-1: imports the app's models, only when run

        _METADATA[root] = schema_contract.load_target_metadata()
    return _METADATA[root]


def _script(rule_id: str, holds: Check, fix: str) -> Script:
    def run(repo: Repo) -> Iterator[Finding]:
        for name in violations(load_metadata(repo), holds):
            yield Finding(rule_id, "", 0, f"{name} breaks the convention: {fix}", key=name)

    return Script(run)


def _shared(rule_id: str, title: str, holds: Check, fix: str, rationale: str) -> dict[str, Any]:
    """Every ``Rule`` argument except ``id`` and ``mode``, which each rule states itself so ``--update`` can flip it."""
    return {
        "title": title,
        "detector": _script(rule_id, holds, fix),
        "scope": SCOPE,
        "waivers": "none",
        "fix": fix,
        "example": EXAMPLE,
        "rationale": rationale,
    }


RULES = [
    Rule(
        id="DATA-1/closed-vocabulary",
        mode="block",
        **_shared(
            "DATA-1/closed-vocabulary",
            "string status/type/kind column without a closed vocabulary",
            _closed_vocabulary,
            "add a CHECK (<column> IN (...)) generated from one Python tuple (_sql_string_values), or "
            'info={"open_vocabulary": True} if extensions may add values',
            "A free-text state column accepts typos and values no code handles; the database should reject them.",
        ),
    ),
    Rule(
        id="DATA-2/naive-timestamp",
        mode="ratchet",
        **_shared(
            "DATA-2/naive-timestamp",
            "DateTime without a time zone",
            _aware_timestamp,
            "use sa.DateTime(timezone=True) and timezone-aware UTC values",
            "Naive timestamps are read in whatever zone the session happens to use; timestamptz is unambiguous.",
        ),
    ),
    Rule(
        id="DATA-3/plain-json",
        mode="block",
        **_shared(
            "DATA-3/plain-json",
            "plain JSON column",
            _not_plain_json,
            "use postgresql.JSONB",
            "Plain JSON cannot be indexed or compared and is re-parsed on every read.",
        ),
    ),
    Rule(
        id="DATA-4/tenant-identity",
        mode="ratchet",
        **_shared(
            "DATA-4/tenant-identity",
            "tenant identity column in a tenant database",
            _no_tenant_identity,
            "a tenant database is the tenant: drop the column; tenant identity is provenance only, never a lookup key",
            "Each tenant has its own database, so a tenant column is redundant and invites cross-tenant lookups.",
        ),
    ),
    Rule(
        id="DATA-5/fk-or-exempt",
        mode="block",
        **_shared(
            "DATA-5/fk-or-exempt",
            "<entity>_id column without a foreign key",
            _fk_or_exempt,
            "add sa.ForeignKey(..., ondelete=...) (CASCADE for owned rows, SET NULL for provenance) or "
            'info={"fk_exempt": "<case>: <why>"} with a case from FK_EXEMPT_CASES (' + ", ".join(FK_EXEMPT_CASES) + ")",
            "A reference without a foreign key dangles silently when its row is deleted.",
        ),
    ),
    Rule(
        id="DATA-5/lifecycle-flag",
        mode="ratchet",
        **_shared(
            "DATA-5/lifecycle-flag",
            "is_active/is_deleted/deleted_at lifecycle flag",
            _no_lifecycle_flag,
            "soft delete is archived_at timestamptz; one flag per state "
            '(a flag that is not lifecycle state declares info={"lifecycle_exempt": "<case>: <why>"} with a case '
            "from LIFECYCLE_EXEMPT_CASES (" + ", ".join(LIFECYCLE_EXEMPT_CASES) + "))",
            "Several overlapping lifecycle flags drift apart; "
            "one archived_at timestamp is the single soft-delete state.",
        ),
    ),
    Rule(
        id="DATA-6/float-money",
        mode="block",
        **_shared(
            "DATA-6/float-money",
            "money stored as Float",
            _exact_money,
            "money is exact sa.Numeric(precision, scale), never Float",
            "Binary floating point cannot represent cents exactly, so sums of costs drift.",
        ),
    ),
]
