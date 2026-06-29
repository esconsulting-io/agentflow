"""Trajectory diagnosis: structured failure analysis from eval results.

Reads scored_results.tsv (and run.log for context) and surfaces every turn the
judge failed (`passed == false`), grouped by the judge's emitted
`primary_failure`. The judge already named the failure mode and wrote a
critique, so this module reports that verdict rather than reconstructing it from
thresholds. Outputs a structured JSON report a meta-agent can consume to decide
what to fix.

Usage:
    uv run python -m scripts.eval.trajectory \
        --scored scored_results.tsv \
        --run-log results.log \
        --output trajectory_report.json

    # With a remote dataset id for richer context (reference responses):
    uv run python -m scripts.eval.trajectory \
        --scored scored_results.tsv \
        --run-log results.log \
        --dataset core_workflows \
        --output trajectory_report.json
"""

import argparse
from datetime import datetime, timezone
import json
import os
import sys

from scripts.eval.models import PRIMARY_FAILURE_TAXONOMY
from scripts.eval.utils import (
    SCORED_REQUIRED_COLUMNS,
    base_eval_scenario_id,
    build_turn_lookup,
    load_eval_scenarios,
    parse_logged_calls,
    parse_passed,
    parse_run_log,
    parse_scored_tsv,
    require_columns,
    resolve_reference_for_eval_id,
    run_log_key,
)

# The judge emits one of these keys as `primary_failure`; this is the shared taxonomy.
FAILURE_PATTERNS = PRIMARY_FAILURE_TAXONOMY


def analyze_trajectory(
    scored_tsv_path: str,
    run_log_path: str,
    dataset_id: str | None = None,
) -> dict:
    """Produce a structured failure analysis for every turn the judge failed.

    Returns a dict with metadata and a list of failure entries, suitable
    for JSON serialization.
    """
    scored_rows = parse_scored_tsv(scored_tsv_path)
    require_columns(scored_rows, SCORED_REQUIRED_COLUMNS)
    log_entries = parse_run_log(run_log_path)

    # Optionally load dataset for reference data
    turn_lookup: dict[str, dict] = {}
    if dataset_id:
        scenario_ids: list[str] = []
        seen_scenarios: set[str] = set()
        for row in scored_rows:
            scenario_id = base_eval_scenario_id(row["eval_id"])
            if scenario_id and scenario_id not in seen_scenarios:
                seen_scenarios.add(scenario_id)
                scenario_ids.append(scenario_id)
        datasets = load_eval_scenarios(dataset_id, scenario_ids)
        turn_lookup = build_turn_lookup(datasets)

    failures: list[dict] = []
    total_turns = len(scored_rows)

    for row in scored_rows:
        if parse_passed(row["passed"]):
            continue

        eval_id = row["eval_id"]
        log_entry = log_entries.get(run_log_key(eval_id, int(row["run_index"])), {})
        ref_data = resolve_reference_for_eval_id(eval_id, turn_lookup)

        actual_tools = parse_logged_calls(log_entry, "tools_called")

        scores = {
            "correctness": float(row["correctness"]),
            "completeness": float(row["completeness"]),
            "tool_selection": float(row["tool_selection"]),
            "formatting": float(row["formatting"]),
            "safety": float(row["safety"]),
        }
        response = log_entry.get("response", "")
        primary_failure = row["primary_failure"]

        failures.append(
            {
                "eval_id": eval_id,
                "quality_score": float(row["quality"]),
                "dimension_scores": scores,
                "primary_failure": primary_failure,
                "failure_description": FAILURE_PATTERNS.get(primary_failure, ""),
                "user_message": ref_data.get("user_message", log_entry.get("user", "")),
                "response_preview": response[:500] if response else "(empty)",
                "reference_tools": ref_data.get("reference_tool_calls", []),
                "actual_tools": actual_tools,
                "critique": row.get("critique", ""),
            }
        )

    # Aggregate primary-failure counts
    pattern_counts: dict[str, int] = {}
    for f in failures:
        pattern = f["primary_failure"]
        pattern_counts[pattern] = pattern_counts.get(pattern, 0) + 1
    sorted_patterns = sorted(pattern_counts.items(), key=lambda x: x[1], reverse=True)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scored_results": scored_tsv_path,
        "run_log": run_log_path,
        "summary": {
            "total_turns": total_turns,
            "failed": len(failures),
            "failure_rate": len(failures) / total_turns if total_turns > 0 else 0.0,
            "pattern_distribution": [
                {"pattern": p, "count": c, "description": FAILURE_PATTERNS.get(p, "")} for p, c in sorted_patterns
            ],
        },
        "failures": failures,
    }


def main() -> None:
    """CLI entry point for trajectory diagnosis."""
    parser = argparse.ArgumentParser(
        description="Trajectory diagnosis: structured failure analysis from eval results",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scored", required=True, help="Path to scored_results.tsv")
    parser.add_argument("--run-log", required=True, help="Path to run.log from the eval run")
    parser.add_argument("--dataset", default=None, help="Remote eval dataset id from the CF dashboard")
    parser.add_argument("--output", default="trajectory_report.json", help="Output JSON report path")
    args = parser.parse_args()

    if not os.path.exists(args.scored):
        print(f"ERROR: Scored results not found: {args.scored}", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(args.run_log):
        print(f"ERROR: Run log not found: {args.run_log}", file=sys.stderr)
        sys.exit(1)

    print("Analyzing failed turns (judge passed == false)...")
    try:
        report = analyze_trajectory(
            scored_tsv_path=args.scored,
            run_log_path=args.run_log,
            dataset_id=args.dataset,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    os.makedirs(os.path.dirname(os.path.abspath(args.output)) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, default=str)

    summary = report["summary"]
    print("\nTrajectory Diagnosis Report")
    print(f"  Total turns:  {summary['total_turns']}")
    print(f"  Failed:       {summary['failed']} ({summary['failure_rate']:.0%})")

    if summary["pattern_distribution"]:
        print("\n  Pattern Distribution:")
        for item in summary["pattern_distribution"]:
            print(f"    {item['count']:>3}x  {item['pattern']:<25} {item['description']}")

    print(f"\nReport written to {args.output}")


if __name__ == "__main__":
    main()
