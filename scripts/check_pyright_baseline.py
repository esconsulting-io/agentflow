"""Reject new type warnings by exact source diagnostic, while retaining zero errors."""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from contextlib import suppress
import io
import json
from pathlib import Path
import tokenize

_ROOT = Path(__file__).resolve().parents[1]
_IGNORED_TOKENS = {tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.ENDMARKER}


def _source_anchors(path: Path) -> tuple[list[tuple[int, int, tuple[str, ...]]], list[tuple[int, int, str]]]:
    source = path.read_text(encoding="utf-8")
    statements = []
    tokens: list[str] = []
    first_line = 0
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.NEWLINE:
            if tokens:
                statements.append((first_line, token.end[0], tuple(tokens)))
                tokens = []
        elif token.type not in _IGNORED_TOKENS:
            if not tokens:
                first_line = token.start[0]
            value = token.string
            if token.type == tokenize.STRING:
                # F-strings retain their exact authored token.
                with suppress(SyntaxError, ValueError):
                    value = repr(ast.literal_eval(value))
            tokens.append(value)

    owners = []

    def visit(node: ast.AST, parents: tuple[str, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parents = (*parents, node.name)
            first_line = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
            owners.append((first_line, node.end_lineno or node.lineno, ".".join(parents)))
        for child in ast.iter_child_nodes(node):
            visit(child, parents)

    visit(ast.parse(source), ())
    return statements, owners


def diagnostic_counts(report: dict, root: Path) -> Counter[str]:
    diagnostics = report["generalDiagnostics"]
    if report["summary"]["filesAnalyzed"] < 1:
        raise ValueError("Pyright did not analyze any source files")
    if report["summary"]["errorCount"] != 0 or any(d["severity"] == "error" for d in diagnostics):
        for diagnostic in diagnostics:
            if diagnostic["severity"] == "error":
                print(f"{diagnostic['file']}: {diagnostic['message']}")
        raise ValueError("Pyright errors must remain zero")
    warnings = [d for d in diagnostics if d["severity"] == "warning"]
    if len(warnings) != report["summary"]["warningCount"]:
        raise ValueError("Incomplete Pyright warning report")
    anchors = {}
    result: Counter[str] = Counter()
    for diagnostic in warnings:
        path = Path(diagnostic["file"]).resolve()
        relative = path.relative_to(root).as_posix()
        if path not in anchors:
            anchors[path] = _source_anchors(path)
        statements, owners = anchors[path]
        line = diagnostic["range"]["start"]["line"] + 1
        statement = next((tokens for start, end, tokens in statements if start <= line <= end), None)
        if statement is None:
            raise ValueError(f"No source statement for {relative}:{line}")
        owner = next((name for start, end, name in reversed(owners) if start <= line <= end), "<module>")
        key = {
            "path": relative,
            "rule": diagnostic["rule"],
            "message": diagnostic["message"],
            "owner": owner,
            "statement": statement,
        }
        result[json.dumps(key, sort_keys=True, ensure_ascii=False)] += 1
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="Complete pyright --outputjson report")
    parser.add_argument("--root", type=Path, default=_ROOT)
    parser.add_argument(
        "--write-baseline", action="store_true", help="Explicitly replace the reviewed legacy inventory"
    )
    args = parser.parse_args()
    root = args.root.resolve()
    actual = diagnostic_counts(json.loads(args.report.read_text()), root)
    baseline_path = root / "verification/pyright_warning_baseline.json"
    if args.write_baseline:
        baseline_path.write_text(
            json.dumps(
                [{**json.loads(key), "count": count} for key, count in sorted(actual.items())],
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
        print(f"Recorded {actual.total()} reviewed legacy warnings across {len(actual)} exact source diagnostics.")
        return 0
    baseline: Counter[str] = Counter()
    for entry in json.loads(baseline_path.read_text()):
        count = entry.pop("count")
        if type(count) is not int or count < 1:
            raise ValueError("Baseline diagnostic counts must be positive integers")
        baseline[json.dumps(entry, sort_keys=True, ensure_ascii=False)] += count
    for label, difference in (("New", actual - baseline), ("Resolved; remove from baseline", baseline - actual)):
        for key, count in sorted(difference.items()):
            diagnostic = json.loads(key)
            print(f"{label}: {diagnostic['path']} [{diagnostic['owner']}] {diagnostic['rule']} x{count}")
            print(diagnostic["message"])
    if actual != baseline:
        return 1
    print(f"Pyright passed: zero errors, {actual.total()} unchanged legacy warnings; new diagnostics are blocked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
