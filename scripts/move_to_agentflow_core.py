"""Run with uv run python -m scripts.move_to_agentflow_core from the checkout.

For an open PR, run uv run python /path/to/moved/scripts/move_to_agentflow_core.py
--branch in the branch checkout with its own editable install before
merging main. This rewrites tracked Python in place without moving files.
Run Ruff afterwards. Use a trusted checkout: resolving attributes imports code.
"""

import argparse
import ast
from functools import cache
from pathlib import Path
import pkgutil
import runpy
import subprocess

# Read the map beside this script even when resolving names in a pre-move branch.
_NAMES = runpy.run_path(str(Path(__file__).resolve().parents[1] / "agentflow_core" / "_legacy_names.py"))
EXACT = _NAMES["EXACT"]
new_name = _NAMES["new_name"]

ROOT = Path.cwd()
PRODUCT = {name for name in EXACT if name.startswith("scripts.")}
SKIP = {
    "scripts/move_to_agentflow_core.py",
    "tests/unit/scripts/test_move_to_agentflow_core.py",
    "tests/component/test_core_imports.py",
    "tests/unit/framework/test_extension_check_imports.py",
    "agentflow_core/_legacy_names.py",
    "agentflow_core/_migration_imports.py",
    "agentflow_core/extensions/check_imports.py",
    "framework/extensions/check_imports.py",
    "scripts/check_extension_api.py",
}


def destination(name: str) -> str:
    for prefix in ("main", ".".join(name.split(".")[:2])):
        if prefix in EXACT and (name == prefix or name.startswith(prefix + ".")):
            return EXACT[prefix] + name[len(prefix) :]
    return new_name(name)


@cache
def resolved(value: str) -> str:
    module, separator, attribute = value.partition(":")
    name = value.replace(":", ".")
    # Bare nouns such as "tools" are data. Handle explicit module arguments separately.
    if "." not in name or destination(name) == name or not all(part.isidentifier() for part in name.split(".")):
        return value
    try:
        # Resolve against the layout of the checkout being rewritten, including pre-move branches.
        target = destination(module) + separator + attribute
        pkgutil.resolve_name(target if (ROOT / "agentflow_core").is_dir() else value)
    except (ImportError, AttributeError, ValueError):
        return value
    return target


def rewrite(source: str) -> str:
    lines = source.encode().splitlines(keepends=True)
    edits = []
    tree = ast.parse(source)
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            target = destination(node.module)
            if node.module == "scripts" and all(f"scripts.{item.name}" in PRODUCT for item in node.names):
                target = "agentflow_core.scripts"
            if target != node.module:
                start = lines[node.lineno - 1].index(node.module.encode(), node.col_offset)
                edits.append((node.lineno, start, start + len(node.module), target))
        elif isinstance(node, ast.Import):
            for item in node.names:
                target = destination(item.name)
                if target != item.name:
                    if not item.asname and "." not in item.name:
                        target += " as " + item.name
                    elif not item.asname:
                        # import a.b binds a, while import a.b as x binds b.
                        root = item.name.partition(".")[0]
                        if root in used:
                            target += f", {destination(root)} as {root}"
                    edits.append((item.lineno, item.col_offset, item.col_offset + len(item.name), target))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.lineno == node.end_lineno:
            target = resolved(node.value)
            if target != node.value:
                raw = lines[node.lineno - 1][node.col_offset : node.end_col_offset].decode()
                edits.append((node.lineno, node.col_offset, node.end_col_offset, raw.replace(node.value, target)))
    for row, start, end, target in sorted(edits, reverse=True):
        line = lines[row - 1]
        lines[row - 1] = line[:start] + target.encode() + line[end:]
    return b"".join(lines).decode()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", action="store_true", help="Only rewrite files changed since origin/main")
    args = parser.parse_args()
    command = ["diff", "--name-only", "--diff-filter=ACMR", "origin/main...HEAD"] if args.branch else ["ls-files"]
    for path in subprocess.check_output(["git", *command, "-z", "--", "*.py"], cwd=ROOT, text=True).split("\0"):
        if (
            not path
            or path in SKIP
            or path.startswith(("examples/", "migrations/", "agentflow_core/migrations/", "rules/fixtures/"))
        ):
            continue
        file = ROOT / path
        if not file.is_file() or file.is_symlink():
            continue
        source = file.read_text()
        try:
            result = rewrite(source)
        except Exception as exc:
            raise RuntimeError(path) from exc
        if result != source:
            file.write_text(result)


if __name__ == "__main__":
    main()
