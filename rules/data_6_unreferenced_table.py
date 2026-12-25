"""DATA-6/unreferenced-table: a declared table that no application code reads or writes.

A table that only its declaration names is dead weight in every tenant database and misleads readers into thinking
it is live (CQ-011: ``read_budget_status`` read a balance table nothing had written since 0195). Every table declared
in the model files must be named by production code or scripts, or be listed with a reason in
``agentflow_core/database/sql_managed_schema.py``: ``RETIRED_TABLES`` (awaiting their DROP migration),
``RETAINED_EVIDENCE_TABLES`` (kept as financial evidence) or ``UNREFERENCED_TABLE_ALLOWLIST`` (live, maintained by
database triggers); each value is ``"<case>: <reason>"`` naming
the declared waiver case of its list. A listed table that code does name again is
a stale entry and is reported too.

Static only: tables come from ``__tablename__`` and ``Table("name", ...)`` in the model files; a reference is the
table name as a word, or a mapped class name in a file that imports ``migration_models``.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import re

from rules.engine.api import PRODUCTION, Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_ID = "DATA-6/unreferenced-table"
MODELS = "agentflow_core/database/migration_models.py"
SQL_MANAGED = "agentflow_core/database/sql_managed_schema.py"
# Files that name tables without reading them: the declarations, the retention catalog and the closed-vocabulary
# catalog (CQ-035).
_CATALOGS = (
    MODELS,
    SQL_MANAGED,
    "agentflow_core/database/table_lifecycle.py",
    "agentflow_core/database/closed_vocabularies.py",
)
READERS = Scope(
    include=(*PRODUCTION.include, "scripts/**"),
    exclude=(*PRODUCTION.exclude, *_CATALOGS),
    suffixes=(".py", ".sql", ".yaml", ".yml", ".json"),
)
_WORD = re.compile(r"\w+")
_ALLOWLISTS = {
    "RETIRED_TABLES": "retired",
    "RETAINED_EVIDENCE_TABLES": "retained-evidence",
    "UNREFERENCED_TABLE_ALLOWLIST": "trigger-maintained",
}
WAIVER_CASES = {
    "retired": "RETIRED_TABLES: nothing reads or writes it; its DROP migration is the next step",
    "retained-evidence": "RETAINED_EVIDENCE_TABLES: nothing reads it, but it is kept as financial evidence",
    "trigger-maintained": "UNREFERENCED_TABLE_ALLOWLIST: live, but only database triggers read or write it",
}


def declared_tables(tree: ast.Module) -> dict[str, tuple[int, str | None]]:
    """``{table: (line, mapped class or None)}`` for ``__tablename__`` classes and ``Table("name", ...)`` calls."""
    found: dict[str, tuple[int, str | None]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for statement in node.body:
                if (
                    isinstance(statement, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in statement.targets)
                    and isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str)
                ):
                    found[statement.value.value] = (node.lineno, node.name)
        elif (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) in {"sa.Table", "Table", "sqlalchemy.Table"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.setdefault(node.args[0].value, (node.lineno, None))
    return found


def allowlists(tree: ast.Module) -> dict[str, tuple[int, str, str]]:
    """``{table: (line, expected case, "<case>: <reason>")}`` from the two literal allowlist dicts."""
    entries: dict[str, tuple[int, str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            target, literal = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, literal = node.targets[0], node.value
        else:
            continue
        if not (isinstance(target, ast.Name) and target.id in _ALLOWLISTS and isinstance(literal, ast.Dict)):
            continue
        case = _ALLOWLISTS[target.id]
        for key, value in zip(literal.keys, literal.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                reason = value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else ""
                entries[key.value] = (key.lineno, case, reason)
    return entries


def run(repo: Repo) -> Iterator[Finding]:
    declared: dict[str, tuple[str, int, str | None]] = {}
    for path in (MODELS, SQL_MANAGED):
        for table, (line, mapped) in declared_tables(repo.source(path).tree).items():
            declared.setdefault(table, (path, line, mapped))
    allowed = allowlists(repo.source(SQL_MANAGED).tree)

    texts = [(repo.root / path).read_text(encoding="utf-8", errors="ignore") for path in repo.files(READERS)]
    # One pass over the tree: table and class names are single words, so a reference is a word in one of these sets.
    words: set[str] = set()
    importer_words: set[str] = set()
    for text in texts:
        found = set(_WORD.findall(text))
        words |= found
        if "migration_models" in text:
            importer_words |= found

    def referenced(table: str, mapped: str | None) -> bool:
        return table in words or mapped in importer_words

    for table, (path, line, mapped) in sorted(declared.items()):
        is_referenced = referenced(table, mapped)
        if table in allowed:
            entry_line, case, entry = allowed[table]
            named, _, reason = entry.partition(": ")
            if named != case or case not in WAIVER_CASES or not reason.strip():
                yield Finding(_ID, SQL_MANAGED, entry_line, f"{table}: entry must read '{case}: <reason>'", key=table)
            elif is_referenced:
                yield Finding(
                    _ID, SQL_MANAGED, entry_line, f"{table}: listed as unreferenced but code names it", key=table
                )
        elif not is_referenced:
            yield Finding(_ID, path, line, f"{table}: no production code or script reads or writes it", key=table)
    for table, (entry_line, _case, _entry) in sorted(allowed.items()):
        if table not in declared:
            yield Finding(_ID, SQL_MANAGED, entry_line, f"{table}: allowlisted but not declared", key=table)


RULE = Rule(
    id=_ID,
    title="declared table that no code reads or writes",
    detector=Script(run),
    mode="block",
    waivers="none",
    waiver_cases=WAIVER_CASES,
    scope=READERS,
    fix=(
        "Delete the table (ORM model or Table() and a DROP migration). If it must stay until a DROP migration, list "
        "it in RETIRED_TABLES; if it is kept as evidence, list it in RETAINED_EVIDENCE_TABLES; if database triggers "
        "maintain it, list it in UNREFERENCED_TABLE_ALLOWLIST. All three live in "
        "agentflow_core/database/sql_managed_schema.py and need a reason."
    ),
    example="agentflow_core/database/sql_managed_schema.py",
    rationale=(
        "Dead tables ship in every tenant database, cost migrations and backups, and read as live: a reader of a "
        "dead table silently returns nothing (CQ-011)."
    ),
)
