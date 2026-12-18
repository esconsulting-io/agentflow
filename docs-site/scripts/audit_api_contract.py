#!/usr/bin/env python3
"""Verify the published OpenAPI and operation pages against a running AgentFlow API."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from typing import Any
from urllib.request import urlopen

from public_operation_policy import DEFERRED_CORE_OPERATIONS, EXCLUDED_OPERATIONS, public_spec

ROOT = Path(__file__).resolve().parents[1]
HTTP_METHODS = ("get", "post", "put", "patch", "delete")


def _load_json(source: str) -> dict[str, Any]:
    if source.startswith(("http://", "https://")):
        with urlopen(source, timeout=15) as response:  # noqa: S310 - explicit http(s) audit source  # nosec B310
            return json.load(response)
    return json.loads(Path(source).read_text())


def _operations(spec: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (method.upper(), path): path_item[method]
        for path, path_item in spec["paths"].items()
        for method in HTTP_METHODS
        if method in path_item
    }


def _without_descriptions(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_descriptions(item) for key, item in value.items() if key not in {"description", "summary"}
        }
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    return value


def _operation_pages() -> tuple[dict[tuple[str, str], list[str]], set[str]]:
    operations: dict[tuple[str, str], list[str]] = {}
    page_paths: set[str] = set()
    for page in ROOT.glob("api-reference/**/*.mdx"):
        relative = page.relative_to(ROOT).with_suffix("").as_posix()
        page_paths.add(relative)
        match = re.search(r"(?m)^api:\s*([A-Z]+)\s+(.+?)\s*$", page.read_text())
        if match is not None:
            operations.setdefault((match.group(1), match.group(2)), []).append(relative)
    return operations, page_paths


def _navigation_pages(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return set().union(*(_navigation_pages(item) for item in value), set())
    if isinstance(value, dict):
        if "pages" in value:
            return _navigation_pages(value["pages"])
        return set().union(
            *(_navigation_pages(item) for item in value.values() if isinstance(item, (dict, list))),
            set(),
        )
    return set()


def _fail(label: str, values: set[tuple[str, str]] | set[str]) -> None:
    if not values:
        return
    rendered = "\n".join(f"  {item}" for item in sorted(values))
    raise SystemExit(f"{label}:\n{rendered}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "source",
        nargs="?",
        default=str(ROOT.parent / "contracts" / "openapi" / "agentflow.openapi.json"),
        help="Running OpenAPI URL or a local OpenAPI JSON file",
    )
    args = parser.parse_args()

    source = _load_json(args.source)
    published_path = ROOT / "openapi.json"
    published = _load_json(str(published_path))
    source_operations = _operations(source)
    raw_published_operations = _operations(published)
    expected_operations = set(source_operations) - EXCLUDED_OPERATIONS

    canonical_spec = ROOT.parent / "contracts" / "openapi" / "agentflow.openapi.json"
    if canonical_spec.exists() and published_path.read_bytes() == canonical_spec.read_bytes():
        # When synced directly from the canonical Core contract, deferred Core operations
        # (e.g. goals) remain in the raw spec while staying filtered out of docs.
        _fail(
            "published OpenAPI contains excluded extension or internal operations",
            (set(raw_published_operations) & EXCLUDED_OPERATIONS) - DEFERRED_CORE_OPERATIONS,
        )
        published_operations = _operations(public_spec(published))
    else:
        if _without_descriptions(published) != _without_descriptions(public_spec(published)):
            raise SystemExit("published OpenAPI contains non-core paths or components")
        published_operations = raw_published_operations

    _fail("missing published operations", expected_operations - set(published_operations))
    _fail("unexpected published operations", set(published_operations) - expected_operations)

    if _without_descriptions(public_spec(source).get("components")) != _without_descriptions(
        public_spec(published).get("components")
    ):
        raise SystemExit("published OpenAPI components differ from the running API beyond descriptions")
    for operation in expected_operations:
        if _without_descriptions(source_operations[operation]) != _without_descriptions(
            published_operations[operation]
        ):
            raise SystemExit(f"published operation differs from the running API beyond descriptions: {operation}")
        if not (published_operations[operation].get("description") or published_operations[operation].get("summary")):
            raise SystemExit(f"published operation has no public summary or description: {operation}")

    documented, page_paths = _operation_pages()
    _fail("operations without API reference pages", expected_operations - set(documented))
    _fail("API reference pages for unpublished operations", set(documented) - expected_operations)

    docs = _load_json(str(ROOT / "docs.json"))
    api_tab = next(tab for tab in docs["navigation"]["tabs"] if tab["tab"] == "API Reference")
    navigation = _navigation_pages(api_tab["groups"])
    operation_page_paths = {page for pages in documented.values() for page in pages}
    _fail("operation pages missing from API navigation", operation_page_paths - navigation)
    _fail("API navigation points to missing pages", navigation - page_paths)

    duplicate_count = sum(len(pages) - 1 for pages in documented.values())
    print(
        f"API contract audit passed: {len(source_operations)} running operations, "
        f"{len(published_operations)} published operations, "
        f"{len(EXCLUDED_OPERATIONS & set(source_operations))} explicit exclusions, "
        f"{len(operation_page_paths)} operation pages, {duplicate_count} intentional duplicate page"
    )


if __name__ == "__main__":
    main()
