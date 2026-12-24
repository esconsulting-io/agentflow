#!/usr/bin/env python3
"""Ensure every MDX page is reachable from Mintlify navigation and every entry exists."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from audit_sdk_resources import DOCS_EXCLUDED_METHODS, DOCS_EXCLUDED_ROOT_NAMESPACES
from public_operation_policy import EXCLUDED_OPERATIONS

ROOT = Path(__file__).resolve().parents[1]

# Customer names are not listed here: rule NEUT-1 (rules/neut_1_customer_names.py) rejects them in every tracked file.
CORE_ONLY_FORBIDDEN_TERMS = (
    "concepts/activity",
    "api-reference/resources/activity/",
    "api-reference/resources/email/",
    "api-reference/resources/tasks/",
    "api-reference/resources/recommendations/",
    "activity timeline",
    "CRM",
    "crm_context",
    "crm_field_mappings",
    "tasks_overview",
    "slack_integration_status",
    "EmailsAgent",
    "TasksAgent",
    "MeetingsAgent",
    "RecordsAgent",
    "Snowflake",
    "account_health",
    "account_recommendations",
    "account_summary",
    "company_news",
    "draft_email",
    "draft_meeting_invite",
    "records_table",
    "tasks_table",
)

EXCLUDED_ROUTE_TERMS = tuple(path for _, path in EXCLUDED_OPERATIONS)
EXCLUDED_SDK_TERMS = tuple(
    [f"client.{namespace}" for namespace in DOCS_EXCLUDED_ROOT_NAMESPACES]
    + [
        f"client.{surface}.{method}"
        for surface, methods_by_language in DOCS_EXCLUDED_METHODS.items()
        for methods in methods_by_language.values()
        for method in methods
    ]
)


def _pages(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return set().union(*(_pages(item) for item in value), set())
    if isinstance(value, dict):
        return set().union(
            *(_pages(item) for key, item in value.items() if key in {"pages", "groups", "tabs"}),
            set(),
        )
    return set()


def _forbidden_references(public_docs: dict[str, str]) -> dict[str, str]:
    return {
        term: path
        for path, content in public_docs.items()
        for term in (*CORE_ONLY_FORBIDDEN_TERMS, *EXCLUDED_ROUTE_TERMS, *EXCLUDED_SDK_TERMS)
        if term.casefold() in f"{path}\n{content}".casefold()
    }


def main() -> None:
    docs = json.loads((ROOT / "docs.json").read_text())
    navigation = _pages(docs["navigation"])
    files = {page.relative_to(ROOT).with_suffix("").as_posix() for page in ROOT.rglob("*.mdx")}
    missing_from_navigation = files - navigation
    missing_files = navigation - files
    if missing_from_navigation or missing_files:
        detail = []
        if missing_from_navigation:
            detail.append("pages missing from navigation: " + ", ".join(sorted(missing_from_navigation)))
        if missing_files:
            detail.append("navigation entries without pages: " + ", ".join(sorted(missing_files)))
        raise SystemExit("\n".join(detail))
    public_docs = {page.relative_to(ROOT).as_posix(): page.read_text() for page in ROOT.rglob("*.mdx")}
    canonical_spec = ROOT.parent / "contracts" / "openapi" / "agentflow.openapi.json"
    spec_path = ROOT / "openapi.json"
    if not (canonical_spec.exists() and spec_path.read_bytes() == canonical_spec.read_bytes()):
        public_docs["openapi.json"] = spec_path.read_text()
    forbidden = _forbidden_references(public_docs)
    if forbidden:
        raise SystemExit(
            "non-core references in core docs:\n"
            + "\n".join(f"  {term}: {page}" for term, page in sorted(forbidden.items()))
        )
    print(f"Navigation audit passed: {len(files)} MDX pages")


if __name__ == "__main__":
    main()
