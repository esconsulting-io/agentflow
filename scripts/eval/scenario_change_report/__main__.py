"""Generate tracked-changes PDFs for eval scenario updates.

Usage:
    uv run python -m scripts.eval.scenario_change_report

    # Explicit batches (merged into one PDF):
    uv run python -m scripts.eval.scenario_change_report \\
        --batch scripts/eval/scenario_change_report/changes/core_100_batch_001.json \\
        --batch scripts/eval/scenario_change_report/changes/core_100_batch_002.json \\
        --output ../agentflow-evals/reports/scenario_changes/core_100_scenario_changes.pdf
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from scripts.eval.scenario_change_report.models import ChangeReport, ScenarioChange, merge_reports
from scripts.eval.scenario_change_report.pdf_builder import ScenarioChangePdfBuilder

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT.parent / "agentflow-evals" / "reports" / "scenario_changes"
DEFAULT_CHANGES_DIR = Path(__file__).resolve().parent / "changes"
DEFAULT_OUTPUT_NAME = "core_100_scenario_changes.pdf"
DEFAULT_TITLE = "CORE-100 Scenario Changes"


def _load_batch(path: Path) -> ChangeReport:
    raw = json.loads(path.read_text(encoding="utf-8"))
    scenarios = [
        ScenarioChange(
            scenario_id=item["scenario_id"],
            explanation=item["explanation"],
            prompt_before=item["prompt_before"],
            prompt_after=item["prompt_after"],
            reference_before=item["reference_before"],
            reference_after=item["reference_after"],
            pr_ref=item.get("pr_ref", ""),
            changed_at=item.get("changed_at", ""),
        )
        for item in raw["scenarios"]
    ]
    return ChangeReport(
        title=raw.get("title", DEFAULT_TITLE),
        subtitle=raw.get("subtitle", path.stem),
        scenarios=scenarios,
    )


def _default_batch_paths() -> list[Path]:
    return sorted(DEFAULT_CHANGES_DIR.glob("core_100_batch_*.json"))


def _combined_subtitle(reports: list[ChangeReport]) -> str:
    parts = [report.subtitle for report in reports if report.subtitle]
    return " · ".join(parts) if parts else "Scenario alignment updates"


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate eval scenario change summary PDF")
    parser.add_argument(
        "--batch",
        action="append",
        default=[],
        help="JSON batch file(s) to merge (repeatable; default: all core_100_batch_*.json)",
    )
    parser.add_argument(
        "--title",
        default=DEFAULT_TITLE,
        help="PDF title when merging multiple batches",
    )
    parser.add_argument(
        "--output",
        default="",
        help=f"Output PDF path (default: {DEFAULT_OUTPUT_ROOT / DEFAULT_OUTPUT_NAME})",
    )
    args = parser.parse_args()

    batch_paths = [Path(path).resolve() for path in args.batch] if args.batch else _default_batch_paths()
    if not batch_paths:
        print(f"ERROR: No batch files found in {DEFAULT_CHANGES_DIR}", file=sys.stderr)
        raise SystemExit(1)

    missing = [path for path in batch_paths if not path.exists()]
    if missing:
        for path in missing:
            print(f"ERROR: Batch file not found: {path}", file=sys.stderr)
        raise SystemExit(1)

    reports = [_load_batch(path) for path in batch_paths]
    if len(reports) == 1:
        report = reports[0]
        if args.title != DEFAULT_TITLE:
            report = ChangeReport(title=args.title, subtitle=report.subtitle, scenarios=report.scenarios)
    else:
        report = merge_reports(reports, title=args.title, subtitle=_combined_subtitle(reports))

    output_path = Path(args.output).resolve() if args.output else (DEFAULT_OUTPUT_ROOT / DEFAULT_OUTPUT_NAME)

    ScenarioChangePdfBuilder(output_path).build(report)
    print(f"PDF written to {output_path} ({len(report.scenarios)} scenario(s) from {len(batch_paths)} batch file(s))")


if __name__ == "__main__":
    main()
