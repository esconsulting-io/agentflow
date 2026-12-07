"""Schema conventions over ``Base.metadata`` (rulebook DATA-1 to DATA-6): new columns must follow them.

Every rule names the columns that break it as ``table.column``. ``verification/schema_conventions_baseline.json``
lists today's offenders per rule; it only shrinks. A column not in the baseline fails, so new tables and columns
follow the conventions while existing ones are fixed by their owners over time.

Rules:

- ``DATA-1/closed-vocabulary``: a string column named ``*status|*type|*kind|*mode|*phase|*role|*scope`` has an
  ``IN (...)`` (or ``= ANY``) CHECK naming it, a SQL enum type, or ``info={"open_vocabulary": True}`` when
  extensions may add values.
- ``DATA-2/naive-timestamp``: every ``DateTime`` is ``timezone=True`` (timestamptz).
- ``DATA-3/plain-json``: JSON columns are ``JSONB``, never plain ``JSON``.
- ``DATA-4/tenant-identity``: a tenant DB holds one tenant, so ``tenant_id``/``tenant_name`` columns need a
  baseline entry (provenance only, never needed to find a row).
- ``DATA-5/fk-or-exempt``: a column ``<entity>_id`` whose entity names a table here has a ``ForeignKey`` or
  ``info={"fk_exempt": "<reason>"}``.
- ``DATA-5/lifecycle-flag``: no new ``is_active``/``is_deleted``/``deleted_at``; soft delete is ``archived_at``.
- ``DATA-6/float-money``: columns matching ``cost|usd|price|charge`` are exact ``Numeric``, never ``Float``.

    python scripts/check_schema_conventions.py            # CI lint and pre-commit
    python scripts/check_schema_conventions.py --report   # current offenders per rule
    python scripts/check_schema_conventions.py --update   # drop baseline entries that were fixed
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
import json
from pathlib import Path
import re
import sys

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import MetaData

_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = _ROOT / "verification" / "schema_conventions_baseline.json"

_CLOSED_VOCABULARY_NAME = re.compile(r"(?:^|_)(?:status|type|kind|mode|phase|role|scope)$")
_MONEY_NAME = re.compile(r"cost|usd|price|charge")
_ENTITY_ID = re.compile(r"(?P<entity>[a-z][a-z0-9_]*)_id")
_TENANT_IDENTITY = frozenset({"tenant_id", "tenant_name"})
_LIFECYCLE_FLAGS = frozenset({"is_active", "is_deleted", "deleted_at"})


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
    if isinstance(exempt, str) and exempt.strip():
        return True
    tables = frozenset(other.name for other in (table.metadata.tables.values() if table.metadata else ()))
    return _referenced_table(match["entity"], tables) is None


def _no_lifecycle_flag(_table: sa.Table, column: sa.Column) -> bool:
    return column.name not in _LIFECYCLE_FLAGS


def _exact_money(_table: sa.Table, column: sa.Column) -> bool:
    return not _MONEY_NAME.search(column.name) or not isinstance(
        column.type, (sa.Float, sa.REAL, postgresql.DOUBLE_PRECISION)
    )


RULES: dict[str, tuple[Callable[[sa.Table, sa.Column], bool], str]] = {
    "DATA-1/closed-vocabulary": (
        _closed_vocabulary,
        "add a CHECK (<column> IN (...)) generated from one Python tuple (_sql_string_values), or "
        'info={"open_vocabulary": True} if extensions may add values',
    ),
    "DATA-2/naive-timestamp": (_aware_timestamp, "use sa.DateTime(timezone=True) and timezone-aware UTC values"),
    "DATA-3/plain-json": (_not_plain_json, "use postgresql.JSONB"),
    "DATA-4/tenant-identity": (
        _no_tenant_identity,
        "a tenant database is the tenant: drop the column; tenant identity is provenance only, never a lookup key",
    ),
    "DATA-5/fk-or-exempt": (
        _fk_or_exempt,
        'add sa.ForeignKey(..., ondelete=...) or info={"fk_exempt": "<why this is not a same-DB reference>"}',
    ),
    "DATA-5/lifecycle-flag": (_no_lifecycle_flag, "soft delete is archived_at timestamptz; one flag per state"),
    "DATA-6/float-money": (_exact_money, "money is exact sa.Numeric(precision, scale), never Float"),
}


def violations(metadata: MetaData) -> dict[str, list[str]]:
    """Per rule, the sorted ``table.column`` names that break it."""
    found: dict[str, list[str]] = {rule: [] for rule in RULES}
    for table in metadata.tables.values():
        for column in table.columns:
            for rule, (holds, _fix) in RULES.items():
                if not holds(table, column):
                    found[rule].append(f"{table.name}.{column.name}")
    return {rule: sorted(names) for rule, names in found.items()}


def load_metadata() -> MetaData:
    sys.path.insert(0, str(_ROOT))
    from migrations import schema_contract

    return schema_contract.load_target_metadata()


def load_baseline() -> dict[str, list[str]]:
    if not BASELINE_PATH.is_file():
        return {rule: [] for rule in RULES}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["rules"]


def write_baseline(rules: dict[str, Iterable[str]]) -> None:
    payload = {
        "_comment": (
            "Columns that already break a schema convention (scripts/check_schema_conventions.py, rulebook DATA-1 to "
            "DATA-6). Shrink-only: `--update` drops fixed entries. Never add one by hand."
        ),
        "rules": {rule: sorted(rules.get(rule, ())) for rule in RULES},
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None, *, metadata: MetaData | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", action="store_true", help="print current offenders per rule and exit 0")
    parser.add_argument("--update", action="store_true", help="drop baseline entries that no longer break a rule")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    args = parser.parse_args(argv)

    current = violations(metadata if metadata is not None else load_metadata())
    if args.report:
        for rule, names in current.items():
            print(f"{rule}: {len(names)}")
            for name in names:
                print(f"    {name}")
        return 0
    if args.regenerate:
        write_baseline(current)
        print(f"Wrote {BASELINE_PATH.relative_to(_ROOT)}: {sum(map(len, current.values()))} entries.")
        return 0

    baseline = load_baseline()
    new = {rule: sorted(set(names) - set(baseline.get(rule, ()))) for rule, names in current.items()}
    fixed = {rule: sorted(set(baseline.get(rule, ())) - set(names)) for rule, names in current.items()}
    if args.update:
        write_baseline({rule: sorted(set(baseline.get(rule, ())) & set(names)) for rule, names in current.items()})
        print(f"Dropped {sum(map(len, fixed.values()))} fixed baseline entries.")
        fixed = {rule: [] for rule in RULES}

    failed = False
    for rule, names in new.items():
        if not names:
            continue
        failed = True
        print(f"[{rule}] {len(names)} column(s) break the convention. Fix: {RULES[rule][1]}.")
        for name in names:
            print(f"    {name}")
    if failed:
        print(
            "\nSchema conventions (rulebook DATA-1 to DATA-6): fix the new columns; never add them to "
            f"{BASELINE_PATH.relative_to(_ROOT)} by hand."
        )
        return 1
    shrinkable = sum(map(len, fixed.values()))
    total = sum(map(len, current.values()))
    message = f"Schema conventions OK: {total} baselined column(s)."
    if shrinkable:
        message += f" {shrinkable} fixed: run `python scripts/check_schema_conventions.py --update`."
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
