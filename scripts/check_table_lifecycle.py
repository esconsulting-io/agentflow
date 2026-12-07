"""Every tenant table declares how it stops growing (rulebook DATA-7).

``framework/database/table_lifecycle.py`` holds one entry per table in ``Base.metadata``. This check fails when:

- a table has no entry, or an entry names a table that does not exist;
- a ``Cascade(parent)`` entry has no ``ON DELETE CASCADE`` foreign key to ``parent``, or the parent has no entry;
- a ``Retention(job_type)`` entry names a job type no ``register_job_handler(...)`` call registers;
- a table is ``Unbounded`` without being in ``verification/table_lifecycle_baseline.json`` (debt only shrinks);
- ``docs/table-retention.md`` is not what ``--write-doc`` generates from the entries.

    python scripts/check_table_lifecycle.py              # CI lint and pre-commit
    python scripts/check_table_lifecycle.py --write-doc  # regenerate docs/table-retention.md
    python scripts/check_table_lifecycle.py --update     # drop baseline tables that are no longer Unbounded
    python scripts/check_table_lifecycle.py --regenerate # owner only: rewrite the baseline from the entries
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterable, Mapping
import json
from pathlib import Path
import sys

import sqlalchemy as sa
from sqlalchemy.schema import MetaData

_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = _ROOT / "verification" / "table_lifecycle_baseline.json"
DOC_PATH = _ROOT / "docs" / "table-retention.md"
_HANDLER_ROOTS = ("framework", "app", "agents", "tools")

sys.path.insert(0, str(_ROOT))
from framework.database.table_lifecycle import (  # noqa: E402
    TABLE_LIFECYCLE,
    Bounded,
    Cascade,
    Keep,
    Lifecycle,
    Retention,
    Unbounded,
)


def load_metadata() -> MetaData:
    from migrations import schema_contract

    return schema_contract.load_target_metadata()


def _string_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        value = getattr(node, "value", None)
        if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants[target.id] = value.value
    return constants


def _module_name(path: Path, root: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def registered_job_types(root: Path = _ROOT) -> frozenset[str]:
    """Job types passed to ``register_job_handler(...)``: a literal, or a string constant (imported or local)."""
    modules: dict[str, ast.Module] = {}
    for name in _HANDLER_ROOTS:
        for path in sorted((root / name).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "register_job_handler" in source or "JOB_TYPE" in source:
                modules[_module_name(path, root)] = ast.parse(source)
    constants = {module: _string_constants(tree) for module, tree in modules.items()}

    def resolve(module: str, name: str) -> str | None:
        if name in constants.get(module, {}):
            return constants[module][name]
        for node in modules[module].body:
            if isinstance(node, ast.ImportFrom) and node.module in constants:
                for alias in node.names:
                    if (alias.asname or alias.name) == name:
                        return constants[node.module].get(alias.name)
        return None

    found: set[str] = set()
    for module, tree in modules.items():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            func = node.func
            if (func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")) != "register_job_handler":
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.add(first.value)
            elif isinstance(first, ast.Name) and (value := resolve(module, first.id)) is not None:
                found.add(value)
    return frozenset(found)


def _defines(path: Path, function: str) -> bool:
    if not path.is_file():
        return False
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function for node in ast.walk(tree)
    )


def _retention_problems(
    entry: Retention, table: sa.Table, tables: Mapping[str, sa.Table], job_types: frozenset[str]
) -> list[str]:
    found: list[str] = []
    if bool(entry.job_type) == bool(entry.loop):
        found.append("Retention names exactly one of job_type or loop")
    elif entry.job_type and entry.job_type not in job_types:
        found.append(f"Retention job type {entry.job_type!r} is not registered")
    elif entry.loop:
        path, _, function = entry.loop.partition(":")
        if not _defines(_ROOT / path, function):
            found.append(f"Retention loop {entry.loop!r} is not a function in that file")
    clock_table, _, clock_column = entry.clock.rpartition(".")
    owner = tables.get(clock_table) if clock_table else table
    if owner is None or clock_column not in owner.columns:
        found.append(f"Retention clock {entry.clock!r} is not a column")
    return found


def problems(
    metadata: MetaData,
    entries: Mapping[str, Lifecycle],
    job_types: frozenset[str],
    baseline: frozenset[str],
) -> list[str]:
    found: list[str] = []
    tables = {table.name: table for table in metadata.tables.values()}
    found.extend(f"{name}: no lifecycle entry" for name in sorted(set(tables) - set(entries)))
    found.extend(f"{name}: entry for a table that does not exist" for name in sorted(set(entries) - set(tables)))
    for name, entry in sorted(entries.items()):
        table = tables.get(name)
        if table is None:
            continue
        if isinstance(entry, Cascade):
            cascades = {
                fk.column.table.name
                for fk in table.foreign_keys
                if fk.ondelete is not None and fk.ondelete.upper() == "CASCADE"
            }
            if entry.parent not in cascades:
                found.append(f"{name}: Cascade({entry.parent!r}) but no ON DELETE CASCADE foreign key to it")
            elif entry.parent not in entries:
                found.append(f"{name}: cascades from {entry.parent!r}, which has no lifecycle entry")
        elif isinstance(entry, Retention):
            found.extend(f"{name}: {problem}" for problem in _retention_problems(entry, table, tables, job_types))
        elif isinstance(entry, Unbounded) and name not in baseline:
            found.append(f"{name}: new Unbounded table; ship its reaper (Retention) instead")
    return found


def _describe(entry: Lifecycle) -> tuple[str, str]:
    if isinstance(entry, Retention):
        runner = (
            f"The `{entry.job_type}` job" if entry.job_type else f"The `{entry.loop.partition(':')[2]}` worker loop"
        )
        return "retention", f"{runner} deletes rows by `{entry.clock}` after {entry.window}."
    if isinstance(entry, Cascade):
        return "cascade", f"Deleted with its `{entry.parent}` row."
    if isinstance(entry, Bounded):
        return "bounded", entry.by
    if isinstance(entry, Keep):
        return "kept", entry.reason
    return "unbounded", f"Grows with {entry.growth}. Nothing deletes it yet; planned: {entry.follow_up}"


def render_doc(entries: Mapping[str, Lifecycle]) -> str:
    rows = [(name, *_describe(entry)) for name, entry in sorted(entries.items())]
    counts: dict[str, int] = {}
    for _, kind, _ in rows:
        counts[kind] = counts.get(kind, 0) + 1
    lines = [
        "# Table retention",
        "",
        "<!-- Generated by `python scripts/check_table_lifecycle.py --write-doc` from",
        "     framework/database/table_lifecycle.py. Do not edit by hand. -->",
        "",
        "How each table in a tenant database stops growing, for sizing storage on a self-hosted install.",
        "",
        "- **retention**: a scheduled job deletes old rows. Change the window with the job's config.",
        "- **cascade**: rows are deleted with their parent row.",
        "- **bounded**: the row count does not grow with traffic.",
        "- **kept**: rows grow with use and are kept on purpose; the note says why.",
        "- **unbounded**: rows grow with traffic and nothing deletes them yet. Plan storage for these.",
        "",
        "Totals: " + ", ".join(f"{kind} {count}" for kind, count in sorted(counts.items())) + ".",
        "",
        "| Table | Lifecycle | Notes |",
        "| --- | --- | --- |",
    ]
    pipe = "\\|"
    lines.extend(f"| `{name}` | {kind} | {note.replace('|', pipe)} |" for name, kind, note in rows)
    return "\n".join(lines) + "\n"


def load_baseline() -> frozenset[str]:
    if not BASELINE_PATH.is_file():
        return frozenset()
    return frozenset(json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["unbounded"])


def write_baseline(tables: Iterable[str]) -> None:
    payload = {
        "_comment": (
            "Tables that grow with traffic and have no reaper yet (rulebook DATA-7, scripts/check_table_lifecycle.py)."
            " Shrink-only: `--update` drops tables that gained a lifecycle. Never add one by hand."
        ),
        "unbounded": sorted(tables),
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None, *, metadata: MetaData | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write-doc", action="store_true", help="regenerate docs/table-retention.md")
    parser.add_argument("--update", action="store_true", help="drop baseline tables that are no longer Unbounded")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    args = parser.parse_args(argv)

    unbounded = frozenset(name for name, entry in TABLE_LIFECYCLE.items() if isinstance(entry, Unbounded))
    if args.regenerate:
        write_baseline(unbounded)
    baseline = load_baseline()
    if args.update:
        write_baseline(baseline & unbounded)
        print(f"Dropped {len(baseline - unbounded)} table(s) from {BASELINE_PATH.relative_to(_ROOT)}.")
        baseline &= unbounded
    doc = render_doc(TABLE_LIFECYCLE)
    if args.write_doc:
        DOC_PATH.write_text(doc, encoding="utf-8")
        print(f"Wrote {DOC_PATH.relative_to(_ROOT)}.")

    found = problems(
        metadata if metadata is not None else load_metadata(), TABLE_LIFECYCLE, registered_job_types(), baseline
    )
    if not DOC_PATH.is_file() or DOC_PATH.read_text(encoding="utf-8") != doc:
        found.append(f"{DOC_PATH.relative_to(_ROOT)} is stale: run python scripts/check_table_lifecycle.py --write-doc")
    stale = sorted(baseline - unbounded)
    if stale:
        found.append(f"baseline lists tables that are no longer Unbounded ({', '.join(stale)}): run --update")
    if found:
        print("Table lifecycle (rulebook DATA-7): every table declares how it stops growing.")
        for line in found:
            print(f"    {line}")
        print("Add or fix the entry in framework/database/table_lifecycle.py.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
