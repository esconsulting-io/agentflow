"""Lint core Alembic revisions above the frozen watermark (rulebook MIG-2 to MIG-5).

History up to the watermark is grandfathered; every newer revision must:

- MIG-2/naming: live in ``NNNN_<slug>.py`` whose stem is its revision id, with a unique number and one string
  ``down_revision`` (history above the watermark is linear).
- MIG-3/downgrade: have a ``downgrade()`` that is a real inverse or raises ``IrreversibleMigration(reason)``.
- MIG-4/online-index: build indexes on existing tables ``CONCURRENTLY`` (``migrations.online_index_v1``).
- MIG-4/timeout: never set ``lock_timeout``/``statement_timeout``; the operator envelope in ``migrations/env.py``
  owns them.
- MIG-5/imports: never import ``framework``, ``app``, ``config`` or ``tools``, even inside a function.
- MIG-5/hot-table: never ``UPDATE``/``DELETE`` a hot table in one statement inside the DDL revision.

A justified exception carries ``# migration-lint: allow <RULE> <reason>`` on the reported line.

    python scripts/check_migrations.py            # lint migrations/versions
    python scripts/check_migrations.py PATH...    # lint specific revision files
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
import re
import sys

_ROOT = Path(__file__).resolve().parents[1]
VERSIONS_DIR = _ROOT / "migrations" / "versions"

# Revisions numbered at or below this are frozen history and are not linted.
WATERMARK = 453
HOT_TABLES = ("conversation_parts", "conversations", "llm_usage_events", "kb_chunks")
FORBIDDEN_IMPORT_ROOTS = frozenset({"framework", "app", "config", "tools"})

_FILENAME = re.compile(r"^(\d{4})_[a-z0-9_]+$")
_PRAGMA = re.compile(r"#\s*migration-lint:\s*allow\s+(?P<rule>[A-Z]+-\d/[a-z-]+)\s+\S")
_SQL_INDEX = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?P<concurrently>CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+ON\s+"
    r"(?:ONLY\s+)?(?:public\.)?(?P<table>\w+)",
    re.IGNORECASE,
)
_SQL_CREATE_TABLE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?(?P<table>\w+)", re.IGNORECASE
)
_SQL_TIMEOUT = re.compile(r"\b(?:lock_timeout|statement_timeout)\b", re.IGNORECASE)
_SQL_HOT_WRITE = re.compile(
    r"\b(?:UPDATE|DELETE\s+FROM)\s+(?:ONLY\s+)?(?:public\.)?(?P<table>" + "|".join(HOT_TABLES) + r")\b",
    re.IGNORECASE,
)

FIXES = {
    "MIG-2/naming": "Create revisions with `make db-new-migration MSG=...` (scripts/new_migration.py): "
    "`NNNN_<slug>.py`, stem == revision id, next number after the single head, one string down_revision.",
    "MIG-3/downgrade": 'Write the inverse, or `raise IrreversibleMigration("<why>")` from '
    "migrations.irreversible. A bare `pass` downgrade strands self-hosters who roll back.",
    "MIG-4/online-index": "Build indexes on existing tables online: "
    "`online_index_v1.create_index_concurrently(name, 'CREATE INDEX CONCURRENTLY ...')`.",
    "MIG-4/timeout": "Remove the SET; migrations/env.py applies the operator's lock and statement timeouts. "
    "Online index builds get their lock budget from migrations.online_index_v1.",
    "MIG-5/imports": "Copy the logic into a versioned, frozen migrations/<name>_v1.py module instead of importing "
    "live framework/app/config/tools code.",
    "MIG-5/hot-table": "Rewrite hot tables with a batched, resumable backfill in its own revision, not one "
    "statement inside the DDL transaction.",
}


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str


def _revision_number(path: Path) -> int | None:
    match = re.match(r"^(\d{4})", path.stem)
    return int(match.group(1)) if match else None


def _module_assignments(tree: ast.Module) -> dict[str, ast.expr]:
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            values[node.target.id] = node.value
    return values


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
            found.append((node.lineno, text))
    return found


def _is_empty_body(body: list[ast.stmt]) -> bool:
    for statement in body:
        if isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue  # docstring or `...`
        return False
    return True


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{func.value.id}.{func.attr}"
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _arg(node: ast.Call, index: int, keyword: str) -> ast.expr | None:
    for kw in node.keywords:
        if kw.arg == keyword:
            return kw.value
    return node.args[index] if len(node.args) > index else None


def _literal(node: ast.expr | None) -> object:
    try:
        return ast.literal_eval(node) if node is not None else None
    except ValueError:
        return None


def lint_file(path: Path, *, display: str | None = None) -> list[Finding]:
    display = display or path.as_posix()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=display)
    lines = source.splitlines()
    findings: list[Finding] = []

    def report(line: int, rule: str, message: str) -> None:
        pragma = _PRAGMA.search(lines[line - 1]) if 0 < line <= len(lines) else None
        if pragma and pragma.group("rule") == rule:
            return
        findings.append(Finding(display, line, rule, message))

    assignments = _module_assignments(tree)

    # MIG-2: naming and linearity.
    if not _FILENAME.match(path.stem):
        report(1, "MIG-2/naming", f"file name {path.name!r} is not NNNN_<lowercase_slug>.py")
    revision = _literal(assignments.get("revision"))
    if revision != path.stem:
        report(1, "MIG-2/naming", f"revision id {revision!r} does not equal the file stem {path.stem!r}")
    down_revision = _literal(assignments.get("down_revision"))
    if not isinstance(down_revision, str):
        line = assignments["down_revision"].lineno if "down_revision" in assignments else 1
        report(line, "MIG-2/naming", f"down_revision must be one revision id string, got {down_revision!r}")

    # MIG-3: downgrade.
    downgrade = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade"),
        None,
    )
    if downgrade is None:
        report(1, "MIG-3/downgrade", "revision has no downgrade()")
    elif _is_empty_body(downgrade.body):
        report(downgrade.lineno, "MIG-3/downgrade", "downgrade() does nothing")
    else:
        for node in ast.walk(downgrade):
            if isinstance(node, ast.Raise) and node.exc is not None:
                raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                if getattr(raised, "id", None) == "NotImplementedError":
                    report(
                        node.lineno, "MIG-3/downgrade", "downgrade() still raises the scaffold's NotImplementedError"
                    )

    # MIG-5: imports, including function-local ones.
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules = [node.module]
        for module in modules:
            if module.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                report(node.lineno, "MIG-5/imports", f"imports live code {module!r}")

    # Tables this revision creates may be indexed without CONCURRENTLY.
    created_tables: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node).endswith("create_table"):
            name = _literal(_arg(node, 0, "table_name"))
            if isinstance(name, str):
                created_tables.add(name)
    for _, text in _strings(tree):
        created_tables.update(match.group("table").lower() for match in _SQL_CREATE_TABLE.finditer(text))

    # MIG-4: online indexes via op.create_index.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_name(node) not in {"op.create_index", "create_index"}:
            continue
        concurrently = next((kw for kw in node.keywords if kw.arg == "postgresql_concurrently"), None)
        if concurrently is not None and _literal(concurrently.value) is True:
            continue
        table = _literal(_arg(node, 1, "table_name"))
        if isinstance(table, str) and table in created_tables:
            continue
        report(node.lineno, "MIG-4/online-index", f"op.create_index on existing table {table!r} is not concurrent")

    # MIG-4 and MIG-5 in SQL text.
    for line, text in _strings(tree):
        for match in _SQL_INDEX.finditer(text):
            if not match.group("concurrently") and match.group("table").lower() not in created_tables:
                report(
                    line,
                    "MIG-4/online-index",
                    f"CREATE INDEX on existing table {match.group('table')!r} is not CONCURRENTLY",
                )
        if _SQL_TIMEOUT.search(text):
            report(line, "MIG-4/timeout", "sets lock_timeout/statement_timeout inside a revision")
        for match in _SQL_HOT_WRITE.finditer(text):
            report(line, "MIG-5/hot-table", f"rewrites hot table {match.group('table')!r} in one statement")
    return findings


def lint_tree(versions_dir: Path = VERSIONS_DIR, *, root: Path = _ROOT) -> list[Finding]:
    paths = sorted(
        p for p in versions_dir.glob("*.py") if (_revision_number(p) or 0) > WATERMARK or _revision_number(p) is None
    )
    findings: list[Finding] = []
    seen_numbers: dict[int, str] = {}
    for path in paths:
        display = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
        findings.extend(lint_file(path, display=display))
        number = _revision_number(path)
        if number is not None:
            if number in seen_numbers:
                findings.append(
                    Finding(display, 1, "MIG-2/naming", f"number {number:04d} is also used by {seen_numbers[number]}")
                )
            seen_numbers[number] = path.name
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", type=Path, help="revision files (default: migrations/versions)")
    args = parser.parse_args(argv)

    if args.paths:
        findings = []
        for path in args.paths:
            number = _revision_number(path)
            if path.suffix == ".py" and (number is None or number > WATERMARK):
                findings.extend(lint_file(path))
    else:
        findings = lint_tree()

    for finding in sorted(findings):
        print(f"{finding.path}:{finding.line}: [{finding.rule}] {finding.message}\n  Fix: {FIXES[finding.rule]}")
    if findings:
        print(f"\n{len(findings)} migration lint finding(s) above watermark {WATERMARK:04d}. Rulebook MIG-2..MIG-5.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
