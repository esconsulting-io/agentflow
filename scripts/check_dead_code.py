"""Dead-code ratchet (rulebook ORG-3): vulture candidates per file only shrink.

Code with no production caller in Core or a listed extension is deleted together with its tests. Tests are not
callers, so ``tests/`` is not scanned. Names reached dynamically are kept out of the count two ways:

- decorators that register a function with a framework (routes, ``@tool``, validators, ...) in ``IGNORE_DECORATORS``;
- whitelists: ``verification/vulture_whitelist.py`` (hand-written dynamic entry points, each with a reason) and
  ``verification/vulture_whitelist_extensions.py`` (generated: every public extension API name, plus every name a
  known extension uses that matches a candidate here).

    python scripts/check_dead_code.py                       # fail if any file gained candidates (typecheck job)
    python scripts/check_dead_code.py --update              # record files that shrank
    python scripts/check_dead_code.py --rename OLD NEW     # transfer findings after git mv, before committing
    python scripts/check_dead_code.py --report [--paths P]  # list current candidates
    python scripts/check_dead_code.py --refresh-extensions CHECKOUT...  # regenerate the extension whitelist

Use --rename with repository-relative paths after staging an unchanged move and updating its callers. It compares
HEAD with the working tree and refuses any other change in findings. Normal checks never infer a move.

Known extensions are scanned from local checkouts passed to ``--refresh-extensions`` (every extension the hosted
fleet installs); CI uses the committed whitelist, so it needs no access to them.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "verification" / "dead_code_baseline.json"
WHITELIST = ROOT / "verification" / "vulture_whitelist.py"
EXTENSION_WHITELIST = ROOT / "verification" / "vulture_whitelist_extensions.py"
API_SNAPSHOT = ROOT / "verification" / "extension_api_v1.json"
VULTURE = "vulture==2.14"
MIN_CONFIDENCE = 60
# scripts/ are operator entry points, so their calls count; tests are not callers.
PATHS = (
    "agentflow_core",
    "agents",
    "app",
    "artifacts",
    "config",
    "connection_providers",
    "framework",
    "main.py",
    "scripts",
    "tools",
)
# migration_models.py declares ORM classes to register tables in metadata (DATA-6 owns table liveness).
EXCLUDE = (
    "*/agentflow_core/migrations/*",
    "*/tests/*",
    "*/__pycache__/*",
    "agentflow_core/extensions/alembic/*",
    "agentflow_core/database/migration_models.py",
)
IGNORE_DECORATORS = (
    "@*router.*",
    "@*_route",
    "@app.*",
    "@tool",
    "@agent",
    "@sub_agent",
    "@artifact",
    "@prompt_block",
    "@entity_resolver",
    "@field_validator",
    "@model_validator",
    "@field_serializer",
    "@model_serializer",
    "@validator",
    "@root_validator",
    "@computed_field",
    "@event.listens_for",
    "@overload",
    "@typing.overload",
    "@abstractmethod",
)
# *_for_testing / _reset_for_testing are the named test seams TEST-3 asks for.
IGNORE_NAMES = ("model_config", "__*__", "_abc_*", "*_for_testing", "_reset_for_testing")
_LINE = re.compile(r"^(?P<path>[^:]+):(?P<line>\d+): (?P<message>unused (?P<kind>\w+) '(?P<name>[^']+)'.*)$")


def _vulture_command(root: Path) -> list[str]:
    runner = shutil.which("uvx")
    base = [runner, "--quiet", VULTURE] if runner else [sys.executable, "-m", "vulture"]
    whitelists = (path.relative_to(ROOT) for path in (WHITELIST, EXTENSION_WHITELIST))
    return [
        *base,
        *PATHS,
        *(str(path) for path in whitelists if (root / path).is_file()),
        "--min-confidence",
        str(MIN_CONFIDENCE),
        "--exclude",
        ",".join(EXCLUDE),
        "--ignore-decorators",
        ",".join(IGNORE_DECORATORS),
        "--ignore-names",
        ",".join(IGNORE_NAMES),
    ]


def candidates(root: Path = ROOT) -> list[dict[str, str]]:
    result = subprocess.run(_vulture_command(root), cwd=root, capture_output=True, text=True, check=False)
    if result.returncode not in (0, 3):  # vulture exits 3 when it finds dead code
        raise SystemExit(f"vulture failed ({result.returncode}): {result.stderr.strip()}")
    found = []
    sources: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        match = _LINE.match(line.strip())
        if match is None or match["path"].startswith("verification/"):
            continue
        if match["kind"] == "variable":
            # Class-level and local "unused variables" are mostly wire fields (pydantic, dataclass, enum members)
            # and unpacking targets; only module-level constants count.
            lines = sources.setdefault(match["path"], (root / match["path"]).read_text(encoding="utf-8").splitlines())
            if lines[int(match["line"]) - 1][:1].isspace():
                continue
        found.append(match.groupdict())
    return found


def per_file(found: list[dict[str, str]]) -> dict[str, int]:
    return dict(sorted(Counter(item["path"] for item in found).items()))


def _load_baseline() -> dict[str, int]:
    if not BASELINE_PATH.is_file():
        return {}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["files"]


def _write_baseline(counts: dict[str, int]) -> None:
    data = {
        "_comment": "ORG-3 vulture candidates per file (scripts/check_dead_code.py). Shrink-only: delete dead code "
        "with its tests, then run --update. Never edit by hand.",
        "total": sum(counts.values()),
        "files": counts,
    }
    BASELINE_PATH.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def _used_names(checkout: Path) -> set[str]:
    names: set[str] = set()
    for path in checkout.rglob("*.py"):
        if any(part in {".venv", "node_modules", ".git"} for part in path.parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.alias):
                names.add(node.name.rpartition(".")[2])
            elif isinstance(node, ast.keyword) and node.arg:
                names.add(node.arg)
    return names


def refresh_extension_whitelist(checkouts: list[Path]) -> int:
    public = set()
    if API_SNAPSHOT.is_file():
        public = {name.rpartition(".")[2] for name in json.loads(API_SNAPSHOT.read_text(encoding="utf-8"))["symbols"]}
    used = set().union(*(_used_names(checkout) for checkout in checkouts)) if checkouts else set()
    EXTENSION_WHITELIST.write_text("", encoding="utf-8")  # measure without the old generated list
    candidate_names = {item["name"] for item in candidates()}
    keep = sorted((public | used) & candidate_names)
    lines = [
        '"""Generated by scripts/check_dead_code.py --refresh-extensions; do not edit (rulebook ORG-3).',
        "",
        "Names Core keeps although nothing in Core calls them: public extension API symbols, and names an",
        "extension installed in the hosted fleet uses. Vulture counts ``_.name`` as a use of ``name``.",
        '"""',
        "",
        "from typing import Any",
        "",
        "_: Any = None",
        "",
        "EXTENSION_CONSUMED = (",
        *(f"    _.{name}," for name in keep),
        ")",
        "",
    ]
    EXTENSION_WHITELIST.write_text("\n".join(lines), encoding="utf-8")
    return len(keep)


def _rename(old: str, new: str) -> int:
    """Transfer one existing allowance only when both the staged move and the scanned files agree."""
    baseline = _load_baseline()
    diff = subprocess.check_output(
        ["git", "--literal-pathspecs", "diff", "--cached", "--name-status", "-z", "-M100%", "HEAD", "--", old, new],
        cwd=ROOT,
    )
    if old not in baseline or new in baseline or diff != f"R100\0{old}\0{new}\0".encode():
        print("Expected a staged, byte-identical rename of a baselined file to a new path.")
        return 1

    # Vulture resolves uses across the entire tree. A changed caller can replace one
    # finding with another even if the moved file is identical and the count is flat.
    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / "head.zip"
        before = Path(tmp) / "head"
        subprocess.run(
            ["git", "archive", "--format=zip", f"--output={archive}", "HEAD", "--", *PATHS, "verification"],
            cwd=ROOT,
            check=True,
        )
        with ZipFile(archive) as snapshot:
            snapshot.extractall(before)
        if (
            (ROOT / old).exists()
            or (ROOT / old).is_symlink()
            or not (ROOT / new).is_file()
            or (ROOT / new).is_symlink()
            or (ROOT / new).read_bytes() != (before / old).read_bytes()
            or BASELINE_PATH.read_bytes() != (before / BASELINE_PATH.relative_to(ROOT)).read_bytes()
        ):
            print("The working tree must contain the exact rename and the unchanged HEAD baseline.")
            return 1
        original = candidates(before)

    current = candidates()
    expected = dict(baseline)
    expected[new] = expected.pop(old)
    if per_file(original) != baseline or per_file(current) != expected:
        print("Rename requires exact per-file counts before and after. Resolve other changes separately.")
        return 1

    def findings(items: list[dict[str, str]], moved: str) -> Counter[tuple[str, str, str]]:
        # Updating imports can shift line numbers in callers, never in the moved file.
        return Counter(
            (
                new if item["path"] == moved else item["path"],
                item["line"] if item["path"] == moved else "",
                item["message"],
            )
            for item in items
        )

    if findings(original, old) != findings(current, new):
        print("The dead-code findings changed.")
        return 1
    _write_baseline(per_file(current))
    print(f"Transferred {expected[new]} unchanged finding(s) from {old} to {new}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rename", nargs=2, metavar=("OLD", "NEW"), help="record one exact staged rename")
    parser.add_argument("--update", action="store_true", help="record files whose count dropped")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline (can add; never in a PR)")
    parser.add_argument("--report", action="store_true", help="list candidates")
    parser.add_argument("--paths", nargs="*", default=(), help="with --report: only these path prefixes")
    parser.add_argument("--refresh-extensions", nargs="*", type=Path, metavar="CHECKOUT")
    args = parser.parse_args(argv)

    if args.rename:
        if args.update or args.regenerate or args.report or args.paths or args.refresh_extensions is not None:
            parser.error("--rename must be used alone")
        return _rename(*args.rename)

    if args.refresh_extensions is not None:
        kept = refresh_extension_whitelist(args.refresh_extensions)
        print(f"{EXTENSION_WHITELIST.relative_to(ROOT)}: {kept} extension-consumed names")
        return 0

    found = candidates()
    counts = per_file(found)
    if args.report:
        for item in found:
            if not args.paths or any(item["path"].startswith(prefix) for prefix in args.paths):
                print(f"{item['path']}:{item['line']} ORG-3 {item['message']}")
        print(f"{sum(counts.values())} candidates in {len(counts)} files")
        return 0
    if args.regenerate:
        _write_baseline(counts)
        print(f"dead-code baseline regenerated: {sum(counts.values())} candidates")
        return 0

    baseline = _load_baseline()
    grown = {path: (baseline.get(path, 0), count) for path, count in counts.items() if count > baseline.get(path, 0)}
    if args.update:
        _write_baseline({path: min(count, baseline[path]) for path, count in counts.items() if path in baseline})
    for path, (allowed, count) in sorted(grown.items()):
        for item in found:
            if item["path"] == path:
                print(f"{path}:{item['line']} ORG-3 {item['message']}")
        print(
            f"{path}: ORG-3 dead-code candidates {allowed} -> {count}. Delete the unused code with its tests, or, if "
            "it is reached dynamically, register it in verification/vulture_whitelist.py with a reason."
        )
    shrunk = sum(1 for path, allowed in baseline.items() if counts.get(path, 0) < allowed)
    if grown:
        return 1
    hint = f" ({shrunk} file(s) shrank; run --update)" if shrunk and not args.update else ""
    print(f"Dead-code ratchet OK: {sum(counts.values())} candidates{hint}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
