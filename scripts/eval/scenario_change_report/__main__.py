"""Generate tracked-changes PDFs for eval scenario updates.

Usage:
    uv run python -m scripts.eval.scenario_change_report \\
        --batch scripts/eval/scenario_change_report/changes/core_100_batch_001.json \\
        --output ../agentflow-evals/reports/scenario_changes/core_100_batch_001.pdf
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from scripts.eval.scenario_change_report.models import ChangeReport, ScenarioChange
from scripts.eval.scenario_change_report.pdf_builder import ScenarioChangePdfBuilder

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT.parent / "agentflow-evals" / "reports" / "scenario_changes"
DEFAULT_CHANGES_DIR = Path(__file__).resolve().parent / "changes"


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
        title=raw.get("title", "Eval Scenario Changes"),
        subtitle=raw.get("subtitle", path.stem),
        scenarios=scenarios,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate eval scenario change summary PDF")
    parser.add_argument(
        "--batch",
        default=str(DEFAULT_CHANGES_DIR / "core_100_batch_001.json"),
        help="JSON batch file describing scenario before/after text",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Output PDF path (default: agentflow-evals/reports/scenario_changes/<batch>.pdf)",
    )
    args = parser.parse_args()

    batch_path = Path(args.batch).resolve()
    if not batch_path.exists():
        print(f"ERROR: Batch file not found: {batch_path}", file=sys.stderr)
        raise SystemExit(1)

    output_path = Path(args.output).resolve() if args.output else (DEFAULT_OUTPUT_ROOT / f"{batch_path.stem}.pdf")

    report = _load_batch(batch_path)
    ScenarioChangePdfBuilder(output_path).build(report)
    print(f"PDF written to {output_path}")


if __name__ == "__main__":
    main()
