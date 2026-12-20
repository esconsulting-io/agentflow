#!/usr/bin/env python3
"""Bind every documented Python `client.*` call to the current SDK signature."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import importlib
import inspect
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Finding:
    page: str
    line: int
    call: str
    detail: str


def _python_fences(path: Path) -> list[tuple[int, str]]:
    lines = path.read_text().splitlines()
    result: list[tuple[int, str]] = []
    start: int | None = None
    language = ""
    body: list[str] = []
    for number, line in enumerate(lines, 1):
        if start is None and line.lstrip().startswith("```"):
            language = line.lstrip()[3:].strip().lower()
            if language.startswith("python") or language == "py":
                start = number + 1
                body = []
            continue
        if start is not None and line.lstrip().startswith("```"):
            result.append((start, "\n".join(body)))
            start = None
            body = []
            continue
        if start is not None:
            body.append(line)
    return result


def _attribute_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return list(reversed(parts))


def _resolve(root: Any, parts: list[str]) -> Any:
    value = root
    for part in parts:
        value = getattr(value, part)
    return value


def _bind(call: ast.Call, target: Any) -> str | None:
    signature = inspect.signature(target)
    positional = [object() for _ in call.args]
    keywords: dict[str, object] = {}
    for keyword in call.keywords:
        if keyword.arg is None:
            return None
        keywords[keyword.arg] = object()
    try:
        signature.bind(*positional, **keywords)
    except TypeError as exc:
        return str(exc)
    return None


def main() -> int:
    sdk_root = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT.parent / "packages" / "sdk-python" / "src").resolve()
    sys.path.insert(0, str(sdk_root))
    from agentflow import AgentFlow, AsyncAgentFlow

    async_client = AsyncAgentFlow(endpoint="http://example.invalid", access_token="audit-token")
    sync_client = AgentFlow(endpoint="http://example.invalid", access_token="audit-token")
    findings: list[Finding] = []
    checked = 0

    pages = [page for section in ("sdk", "concepts", "guides") for page in sorted((ROOT / section).glob("*.mdx"))]
    for page in pages:
        for fence_line, source in _python_fences(page):
            try:
                tree = ast.parse(source)
            except SyntaxError as exc:
                findings.append(
                    Finding(page.relative_to(ROOT).as_posix(), fence_line + (exc.lineno or 1) - 1, "<syntax>", str(exc))
                )
                continue
            imported: dict[str, Any] = {}
            for statement in tree.body:
                if not isinstance(statement, ast.ImportFrom) or statement.module not in {
                    "agentflow",
                    "agentflow.models",
                }:
                    continue
                module = importlib.import_module(statement.module)
                for alias in statement.names:
                    if alias.name == "*":
                        continue
                    imported[alias.asname or alias.name] = getattr(module, alias.name)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                chain = _attribute_chain(node.func)
                if isinstance(node.func, ast.Name) and node.func.id in imported:
                    checked += 1
                    error = _bind(node, imported[node.func.id])
                    if error is not None:
                        findings.append(
                            Finding(
                                page.relative_to(ROOT).as_posix(),
                                fence_line + node.lineno - 1,
                                node.func.id,
                                error,
                            )
                        )
                    continue
                if not chain or chain[0] != "client" or len(chain) < 2:
                    continue
                checked += 1
                relative = chain[1:]
                targets: list[Any] = []
                errors: list[str] = []
                for client in (async_client, sync_client):
                    try:
                        targets.append(_resolve(client, relative))
                    except AttributeError as exc:
                        errors.append(str(exc))
                if not targets:
                    findings.append(
                        Finding(
                            page.relative_to(ROOT).as_posix(),
                            fence_line + node.lineno - 1,
                            ".".join(chain),
                            "; ".join(errors),
                        )
                    )
                    continue
                binding_errors = [error for target in targets if (error := _bind(node, target)) is not None]
                if len(binding_errors) == len(targets):
                    findings.append(
                        Finding(
                            page.relative_to(ROOT).as_posix(),
                            fence_line + node.lineno - 1,
                            ".".join(chain),
                            " | ".join(binding_errors),
                        )
                    )

    print(f"checked {checked} documented client calls")
    for finding in findings:
        print(f"{finding.page}:{finding.line}: {finding.call}: {finding.detail}")
    print(f"findings: {len(findings)}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
