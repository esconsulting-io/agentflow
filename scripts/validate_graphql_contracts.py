#!/usr/bin/env python3
"""Validate AgentFlow GraphQL documents against the Syncly API schema."""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable

from graphql import GraphQLError, build_schema, parse, validate

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCAN_PATHS = ("tools", "framework", "app")
EXCLUDED_DIR_NAMES = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "node_modules",
}
GRAPHQL_OPERATION_RE = re.compile(r"^\s*(query|mutation|subscription)\s+[_A-Za-z][_0-9A-Za-z]*(?:\s*[(@{]|\s*$)")


@dataclass(frozen=True)
class GraphQLDocument:
    path: Path
    line: int
    source: str


@dataclass(frozen=True)
class ValidationFailure:
    document: GraphQLDocument
    errors: tuple[GraphQLError, ...]


def _default_api_root() -> Path:
    return PROJECT_ROOT.parents[1] / "api"


def _path_label(path: Path) -> str:
    try:
        return path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _validate_api_root(api_root: Path) -> Path:
    api_root = api_root.expanduser().resolve()
    if not api_root.exists():
        raise FileNotFoundError(f"Syncly API root does not exist: {api_root}")
    if not api_root.is_dir():
        raise FileNotFoundError(f"Syncly API root is not a directory: {api_root}")
    if not (api_root / "src" / "gql" / "typedefs.ts").exists():
        raise FileNotFoundError(f"Syncly API GraphQL typedefs were not found under: {api_root}")
    return api_root


def _load_schema_from_api(api_root: Path) -> str:
    api_root = _validate_api_root(api_root)
    script = """
const { makeExecutableSchema } = require('@graphql-tools/schema');
const { printSchema } = require('graphql');
const { typeDefs } = require('./src/gql/typedefs');
const schema = makeExecutableSchema({ typeDefs, resolvers: {} });
process.stdout.write(printSchema(schema));
"""
    try:
        result = subprocess.run(
            ["node", "-r", "ts-node/register/transpile-only", "-e", script],
            cwd=api_root,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"failed to load Syncly API GraphQL schema from {api_root}: {exc}") from exc

    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise RuntimeError(f"failed to print Syncly API GraphQL schema from {api_root}: {stderr}")
    return result.stdout


def _load_schema(args: argparse.Namespace) -> str:
    if args.schema_file:
        return Path(args.schema_file).read_text(encoding="utf-8")

    api_root = Path(args.api_root or os.getenv("SYNCLY_API_ROOT") or _default_api_root()).expanduser().resolve()
    return _load_schema_from_api(api_root)


def _is_graphql_document(source: str) -> bool:
    return bool(GRAPHQL_OPERATION_RE.match(source))


def _dynamic_string_preview(node: ast.AST) -> str | None:
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value for value in node.values if isinstance(value, ast.Constant) and isinstance(value.value, str)
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _dynamic_string_preview(node.left)
        right = _dynamic_string_preview(node.right)
        if left is None or right is None:
            return None
        return left + right
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _iter_python_files(paths: Iterable[str]) -> Iterable[Path]:
    for raw_path in paths:
        path = (PROJECT_ROOT / raw_path).resolve()
        if path.is_file() and path.suffix == ".py":
            yield path
            continue
        if not path.is_dir():
            raise FileNotFoundError(f"scan path does not exist: {raw_path}")
        for candidate in sorted(path.rglob("*.py")):
            if any(part in EXCLUDED_DIR_NAMES for part in candidate.parts):
                continue
            yield candidate


def _collect_documents(paths: Iterable[str]) -> tuple[list[GraphQLDocument], list[str]]:
    documents: list[GraphQLDocument] = []
    load_errors: list[str] = []

    for path in _iter_python_files(paths):
        try:
            source_text = path.read_text(encoding="utf-8")
            tree = ast.parse(source_text)
        except OSError as exc:
            load_errors.append(f"{_path_label(path)}: {exc}")
            continue
        except UnicodeDecodeError as exc:
            load_errors.append(f"{_path_label(path)}: {exc}")
            continue
        except SyntaxError as exc:
            load_errors.append(f"{_path_label(path)}: {exc}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.JoinedStr, ast.BinOp)):
                preview = _dynamic_string_preview(node)
                if preview is not None and _is_graphql_document(preview):
                    label = f"{_path_label(path)}:{getattr(node, 'lineno', 1)}"
                    load_errors.append(
                        f"{label}: dynamic GraphQL documents are not supported; use a single literal string"
                    )
                continue

            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            source = node.value
            if not _is_graphql_document(source):
                continue
            documents.append(GraphQLDocument(path=path, line=getattr(node, "lineno", 1), source=source))

    return documents, load_errors


def _validate_documents(schema_sdl: str, documents: list[GraphQLDocument]) -> list[ValidationFailure]:
    schema = build_schema(schema_sdl)
    failures: list[ValidationFailure] = []

    for document in documents:
        try:
            parsed = parse(document.source)
        except GraphQLError as exc:
            failures.append(ValidationFailure(document=document, errors=(exc,)))
            continue
        errors = validate(schema, parsed)
        if errors:
            failures.append(ValidationFailure(document=document, errors=tuple(errors)))

    return failures


def _print_failures(failures: list[ValidationFailure]) -> None:
    print(f"GraphQL contract validation failed for {len(failures)} document(s):", file=sys.stderr)
    for failure in failures:
        print(f"\n{_path_label(failure.document.path)}:{failure.document.line}", file=sys.stderr)
        for error in failure.errors:
            print(f"  - {error.message}", file=sys.stderr)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--api-root",
        help="Path to the Syncly API repo. Defaults to SYNCLY_API_ROOT or the sibling Syncly/api checkout.",
    )
    parser.add_argument("--schema-file", help="Validate against a pre-printed GraphQL SDL file instead of an API repo.")
    parser.add_argument(
        "paths",
        nargs="*",
        default=list(DEFAULT_SCAN_PATHS),
        help="Files or directories to scan, relative to the AgentFlow repo root.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        schema_sdl = _load_schema(args)
        documents, load_errors = _collect_documents(args.paths)
        failures = _validate_documents(schema_sdl, documents)
    except (FileNotFoundError, RuntimeError, GraphQLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if load_errors:
        print("GraphQL contract validation could not scan every Python file:", file=sys.stderr)
        for error in load_errors:
            print(f"  - {error}", file=sys.stderr)
        return 2

    if failures:
        _print_failures(failures)
        return 1

    print(f"GraphQL contract validation passed for {len(documents)} document(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
