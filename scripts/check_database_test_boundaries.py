from __future__ import annotations

import argparse
import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_CANONICAL_BINDINGS = frozenset(
    {
        "framework.database.connection.get_async_session",
        "framework.database.connection.resolved_tenant_name",
    }
)
_PATCH_CALLS = frozenset({"patch", "setattr", "object"})


def violations(source: str, filename: str) -> list[tuple[int, str]]:
    tree = ast.parse(source, filename=filename)
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def name(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{name(node.value)}.{node.attr}"
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return ""

    found: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        targets: list[str] = []
        if isinstance(node, ast.Call):
            keywords = {keyword.arg: keyword.value for keyword in node.keywords}
            target = node.args[0] if node.args else keywords.get("target")
            attribute = node.args[1] if len(node.args) >= 2 else keywords.get("name", keywords.get("attribute"))
            if name(node.func).rsplit(".", 1)[-1] in _PATCH_CALLS and target is not None:
                targets.append(name(target))
                if attribute is not None:
                    targets.append(f"{name(target)}.{name(attribute)}")
        elif isinstance(node, ast.Assign):
            targets.extend(name(target) for target in node.targets if isinstance(target, ast.Attribute))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Attribute):
            targets.append(name(node.target))
        found.update((node.lineno, target) for target in targets if target in _CANONICAL_BINDINGS)
    return sorted(found)


def main() -> int:
    parser = argparse.ArgumentParser(description="Keep database test doubles local to their consuming module.")
    parser.add_argument("--root", type=Path, default=_ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / "tests").is_dir():
        parser.error(f"{root} is not an AgentFlow source tree; missing tests/")
    failed = False
    for path in sorted((root / "tests").rglob("*.py")):
        for line, target in violations(path.read_text(encoding="utf-8"), str(path)):
            failed = True
            print(
                f"{path.relative_to(root)}:{line}: AF004 replacing {target} leaks the double into every module "
                f"imported while it is installed. Patch the consuming module's {target.rsplit('.', 1)[-1]} binding."
            )
    if not failed:
        print("Database test boundaries passed.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
