#!/usr/bin/env python3
"""Render an oasdiff breaking-change report as a concise PR comment."""

from argparse import ArgumentParser
import html
from pathlib import Path
import re

COMMENT_MARKER = "<!-- agentflow-api-contract-impact -->"
NO_BREAKING_CHANGES = "No breaking changes"
_ENDPOINT_PATTERN = re.compile(r"^\s*in API\s+([A-Z]+)\s+(\S+)\s*$", re.MULTILINE)
_MAX_REPORT_CHARS = 30_000


def extract_impacted_endpoints(report: str) -> list[tuple[str, str]]:
    """Return unique impacted HTTP operations in deterministic order."""
    return sorted(set(_ENDPOINT_PATTERN.findall(report)), key=lambda endpoint: (endpoint[1], endpoint[0]))


def has_breaking_changes(report: str) -> bool:
    return report.strip() != NO_BREAKING_CHANGES


def render_comment(report: str, run_url: str) -> str:
    """Render a warning or resolved-state comment from an oasdiff report."""
    report = report.strip()
    if not has_breaking_changes(report):
        return "\n".join(
            (
                COMMENT_MARKER,
                "> [!NOTE]",
                "> **The latest revision no longer contains potentially destructive `/api/v1` contract changes.**",
                "",
                f"[View the API contract analysis run]({run_url}).",
            )
        )

    endpoints = extract_impacted_endpoints(report)
    endpoint_lines = [f"- `{method} {path}`" for method, path in endpoints]
    if not endpoint_lines:
        endpoint_lines = ["- The detector reported a shared schema change without an operation-specific path."]

    escaped_report = html.escape(report[:_MAX_REPORT_CHARS])
    if len(report) > _MAX_REPORT_CHARS:
        escaped_report += "\n\n[Report truncated; use the workflow artifact for the complete output.]"

    return "\n".join(
        (
            COMMENT_MARKER,
            "> [!CAUTION]",
            "> **Potentially destructive `/api/v1` API contract changes detected.**",
            "> These changes may break deployed clients. Review every item below and preserve backward compatibility "
            "before merging.",
            "",
            f"### Impacted endpoints ({len(endpoints)})",
            "",
            *endpoint_lines,
            "",
            "<details>",
            "<summary>Full compatibility report</summary>",
            "",
            "<pre>",
            escaped_report,
            "</pre>",
            "</details>",
            "",
            f"[View the API contract analysis run]({run_url}). "
            "This check is advisory and does not currently block merging.",
        )
    )


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="oasdiff report file")
    parser.add_argument("output", type=Path, help="Destination Markdown file")
    parser.add_argument("--run-url", required=True, help="URL of the analysis workflow run")
    args = parser.parse_args()

    comment = render_comment(args.report.read_text(encoding="utf-8"), args.run_url)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(f"{comment}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
