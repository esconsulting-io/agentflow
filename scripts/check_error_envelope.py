"""ERR-1 error-envelope gate: one error shape on the wire, built in one place.

Two patterns are checked in production code:

- ``detail={"code": ...}`` or ``detail={"error_code": ...}`` dict literals. They hand-build a second error envelope
  inside ``HTTPException.detail``. Raise ``ApiError(status_code, code, message, details)`` from app.api_errors
  instead. Existing sites are baselined per file in ``verification/error_envelope_baseline.json`` and may only
  shrink; converting them is deferred with the rest of ERR-1.
- Reads of the ``X-AgentFlow-Error-Code`` header as input (``headers.get(...)`` or ``headers[...]``). The header is
  an output copy of the envelope code; only the HTTPException adapter in app/asgi.py reads it, to build that envelope.

    python scripts/check_error_envelope.py            # check (CI, pre-commit)
    python scripts/check_error_envelope.py --update   # lower the baseline after fixes
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Iterable
import json
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
_PYTHON_ROOTS = ("agents", "app", "artifacts", "config", "connection_providers", "content_packs", "framework", "tools")
_BASELINE = _ROOT / "verification" / "error_envelope_baseline.json"
_CODE_KEYS = frozenset({"code", "error_code"})
_HEADER = "x-agentflow-error-code"
_HEADER_CONSTANT = "AGENTFLOW_ERROR_CODE_HEADER"
_HEADER_READERS = frozenset({"app/asgi.py"})


def _is_header_ref(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.lower() == _HEADER
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return name == _HEADER_CONSTANT


def detail_code_dicts(tree: ast.AST) -> Iterable[int]:
    """Lines of ``detail=`` dict literals that carry a ``code`` or ``error_code`` key."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            value = keyword.value
            if (
                keyword.arg == "detail"
                and isinstance(value, ast.Dict)
                and any(isinstance(key, ast.Constant) and key.value in _CODE_KEYS for key in value.keys)
            ):
                yield value.lineno


def header_reads(tree: ast.AST) -> Iterable[int]:
    """Lines that read the error-code header: ``x.get(HEADER)`` or ``x[HEADER]`` in load context."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            if node.args and _is_header_ref(node.args[0]):
                yield node.lineno
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and _is_header_ref(node.slice):
            yield node.lineno


def scan(root: Path = _ROOT) -> tuple[Counter[str], list[str]]:
    """Per-file ``detail=`` code-dict counts, and header-read errors."""
    counts: Counter[str] = Counter()
    errors: list[str] = []
    for top in _PYTHON_ROOTS:
        for path in sorted((root / top).rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            counts.update({relative: sum(1 for _ in detail_code_dicts(tree))})
            if relative not in _HEADER_READERS:
                errors.extend(
                    f"{relative}:{line}: reads X-AgentFlow-Error-Code as input; read the envelope `code` instead"
                    for line in header_reads(tree)
                )
    return +counts, errors


def regressions(counts: Counter[str], baseline: dict[str, int]) -> list[str]:
    return [
        f"{path}: {count} detail= dict(s) with a code key (baseline {baseline.get(path, 0)}). Raise "
        "ApiError(status_code, code, message, details) from app.api_errors instead of a coded HTTPException detail."
        for path, count in sorted(counts.items())
        if count > baseline.get(path, 0)
    ]


def main(argv: list[str] | None = None, *, root: Path = _ROOT, baseline_path: Path = _BASELINE) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update", action="store_true", help="lower baseline counts to the current ones")
    args = parser.parse_args(argv)

    baseline: dict[str, int] = json.loads(baseline_path.read_text(encoding="utf-8"))
    counts, errors = scan(root)
    errors.extend(regressions(counts, baseline))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    lowered = {path: counts[path] for path in baseline if counts[path] > 0}
    if lowered != baseline:
        if args.update:
            baseline_path.write_text(json.dumps(dict(sorted(lowered.items())), indent=2) + "\n", encoding="utf-8")
            print("Error-envelope baseline lowered.")
        else:
            print("Error-envelope gate OK. The baseline can shrink: run with --update.")
        return 0
    print(f"Error-envelope gate OK ({sum(counts.values())} baselined detail= code dicts).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
