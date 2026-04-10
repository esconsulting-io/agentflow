#!/usr/bin/env python3
"""Generate/check an auto-generated endpoint index in docs/api-reference/overview.mdx.

The index is sourced from docs/openapi.json and written between:
<!-- OPENAPI_ENDPOINT_INDEX:START -->
<!-- OPENAPI_ENDPOINT_INDEX:END -->
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

METHOD_ORDER = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
START_MARKER = "<!-- OPENAPI_ENDPOINT_INDEX:START -->"
END_MARKER = "<!-- OPENAPI_ENDPOINT_INDEX:END -->"


def _summary(operation: dict) -> str:
    summary = (operation.get("summary") or operation.get("description") or operation.get("operationId") or "").strip()
    return " ".join(summary.split())


def build_index_markdown(openapi_path: Path) -> str:
    data = json.loads(openapi_path.read_text(encoding="utf-8"))
    paths = data.get("paths", {})

    rows: list[tuple[str, str, str]] = []
    for path in sorted(paths.keys()):
        operations = paths[path]
        for method in METHOD_ORDER:
            op = operations.get(method.lower())
            if not isinstance(op, dict):
                continue
            rows.append((method, path, _summary(op)))

    lines = [
        f"_Generated from `docs/openapi.json` ({len(rows)} operations)._",
        "",
        "| Method | Path | Summary |",
        "|---|---|---|",
    ]
    for method, path, summary in rows:
        lines.append(f"| `{method}` | `{path}` | {summary} |")

    return "\n".join(lines)


def update_doc(doc_path: Path, index_markdown: str, check: bool) -> int:
    content = doc_path.read_text(encoding="utf-8")
    start = content.find(START_MARKER)
    end = content.find(END_MARKER)

    if start == -1 or end == -1 or end < start:
        raise RuntimeError(f"Could not find marker block in {doc_path}. Expected {START_MARKER} ... {END_MARKER}.")

    start_content = start + len(START_MARKER)
    current = content[start_content:end].strip("\n")
    desired = "\n" + index_markdown + "\n"

    if current == index_markdown:
        print(f"API endpoint index is up to date: {doc_path}")
        return 0

    if check:
        print(f"API endpoint index is out of date: {doc_path}")
        print("Run: python3 scripts/docs/update_api_reference_index.py")
        return 1

    new_content = content[:start_content] + desired + content[end:]
    doc_path.write_text(new_content, encoding="utf-8")
    print(f"Updated API endpoint index: {doc_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the index is out of date")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    openapi_path = repo_root / "docs" / "openapi.json"
    doc_path = repo_root / "docs" / "api-reference" / "overview.mdx"

    index_markdown = build_index_markdown(openapi_path)
    return update_doc(doc_path, index_markdown, check=args.check)


if __name__ == "__main__":
    sys.exit(main())
