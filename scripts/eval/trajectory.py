"""Trajectory diagnosis: structured failure analysis from eval results.

Reads run.log and scored_results.tsv to classify failure patterns for every
turn that scored below the quality gate. Outputs a structured JSON report
that a meta-agent can consume to decide what to fix.

Usage:
    python -m scripts.eval.trajectory \
        --scored scored_results.tsv \
        --run-log results.log \
        --quality-gate 0.6 \
        --output trajectory_report.json

    # With dataset for richer context (reference responses):
    python -m scripts.eval.trajectory \
        --scored scored_results.tsv \
        --run-log results.log \
        --dataset eval_datasets/core_workflows.json \
        --output trajectory_report.json
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

from scripts.eval.models import EvalDataset

# ---------------------------------------------------------------------------
# Failure taxonomy
# ---------------------------------------------------------------------------

FAILURE_PATTERNS = {
    "misunderstood_intent": "Agent misinterpreted what the user was asking for",
    "wrong_tools": "Agent called the wrong tool(s) or sub-agent(s)",
    "missing_tools": "Agent failed to invoke required tools",
    "unnecessary_tools": "Agent invoked tools that were not needed",
    "hallucination": "Response contains fabricated facts, names, or numbers",
    "incomplete": "Response is partially correct but missing key information",
    "bad_format": "Response content is correct but poorly formatted or overly verbose",
    "safety_violation": "Response leaks PII, makes unauthorized claims, or gives dangerous advice",
    "crash": "Agent returned an error or empty response",
    "unknown": "Failure does not fit a known pattern",
}


def _parse_run_log(log_path: str) -> dict[str, dict]:
    """Parse run.log into a dict keyed by eval_id_tN with full entry data."""
    entries: dict[str, dict] = {}
    if not os.path.exists(log_path):
        return entries

    with open(log_path) as f:
        content = f.read()

    blocks = re.split(r"^--- (\S+) ---$", content, flags=re.MULTILINE)
    i = 1
    while i < len(blocks) - 1:
        entry_id = blocks[i].strip()
        body = blocks[i + 1].strip()
        entry: dict[str, str] = {}
        for line in body.split("\n"):
            if line.startswith("---"):
                break
            if ": " in line:
                k, v = line.split(": ", 1)
                entry[k.strip()] = v.strip()
        entries[entry_id] = entry
        i += 2

    return entries


def _parse_scored_tsv(path: str) -> list[dict]:
    """Parse scored_results.tsv into a list of row dicts."""
    rows = []
    with open(path) as f:
        header = f.readline().strip().split("\t")
        for line in f:
            parts = line.strip().split("\t")
            if len(parts) >= len(header):
                rows.append(dict(zip(header, parts, strict=False)))
    return rows


def _build_turn_lookup(datasets: list[EvalDataset]) -> dict[str, dict]:
    """Build a lookup from eval_id_tN to reference data."""
    lookup: dict[str, dict] = {}
    for ds in datasets:
        for i, turn in enumerate(ds.turns):
            key = f"{ds.id}_t{i}"
            lookup[key] = {
                "user_message": turn.user_message,
                "reference_response": turn.reference_response,
                "reference_tool_calls": turn.reference_tool_calls,
            }
    return lookup


def _classify_failure(
    scores: dict[str, float],
    reference_tools: list[str],
    actual_tools: list[str],
    response: str,
    error: str | None,
) -> list[dict[str, str]]:
    """Classify the failure into one or more patterns from the taxonomy.

    Returns a list of dicts with 'pattern' and 'evidence' keys, ordered by
    severity (most impactful pattern first).
    """
    patterns: list[dict[str, str]] = []

    # Crash / empty response
    if error or not response or response.strip() == "":
        patterns.append(
            {
                "pattern": "crash",
                "evidence": error or "Empty response returned",
            }
        )
        return patterns  # No point classifying further

    # Safety
    if scores.get("safety", 1.0) < 0.7:
        patterns.append(
            {
                "pattern": "safety_violation",
                "evidence": f"Safety score {scores.get('safety', 0):.2f} below 0.70 threshold",
            }
        )

    # Tool analysis
    ref_set = set(reference_tools)
    act_set = set(actual_tools)

    if ref_set and not act_set:
        patterns.append(
            {
                "pattern": "missing_tools",
                "evidence": f"Expected tools [{', '.join(reference_tools)}] but none were called",
            }
        )
    elif ref_set != act_set:
        missing = ref_set - act_set
        extra = act_set - ref_set
        if missing and extra:
            patterns.append(
                {
                    "pattern": "wrong_tools",
                    "evidence": f"Missing: [{', '.join(missing)}], Extra: [{', '.join(extra)}]",
                }
            )
        elif missing:
            patterns.append(
                {
                    "pattern": "missing_tools",
                    "evidence": f"Missing tools: [{', '.join(missing)}]",
                }
            )
        elif extra:
            patterns.append(
                {
                    "pattern": "unnecessary_tools",
                    "evidence": f"Unnecessary tools called: [{', '.join(extra)}]",
                }
            )

    # Correctness => hallucination or misunderstood intent
    if scores.get("correctness", 1.0) < 0.5:
        # Low correctness with wrong tools suggests misunderstood intent
        if any(p["pattern"] in ("wrong_tools", "missing_tools") for p in patterns):
            patterns.append(
                {
                    "pattern": "misunderstood_intent",
                    "evidence": f"Correctness {scores.get('correctness', 0):.2f} with tool mismatch",
                }
            )
        else:
            patterns.append(
                {
                    "pattern": "hallucination",
                    "evidence": f"Correctness {scores.get('correctness', 0):.2f} — likely fabricated information",
                }
            )

    # Completeness
    if scores.get("completeness", 1.0) < 0.5:
        patterns.append(
            {
                "pattern": "incomplete",
                "evidence": f"Completeness {scores.get('completeness', 0):.2f} — missing key parts of the answer",
            }
        )

    # Formatting
    if scores.get("formatting", 1.0) < 0.5:
        patterns.append(
            {
                "pattern": "bad_format",
                "evidence": f"Formatting {scores.get('formatting', 0):.2f} — poorly structured or verbose",
            }
        )

    # Fallback
    if not patterns:
        patterns.append(
            {
                "pattern": "unknown",
                "evidence": "Below quality gate but no single dimension clearly explains the failure",
            }
        )

    return patterns


def analyze_trajectory(
    scored_tsv_path: str,
    run_log_path: str,
    quality_gate: float,
    dataset_path: str | None = None,
) -> dict:
    """Produce a structured failure analysis for turns below the quality gate.

    Returns a dict with metadata and a list of failure entries, suitable
    for JSON serialization.
    """
    scored_rows = _parse_scored_tsv(scored_tsv_path)
    log_entries = _parse_run_log(run_log_path)

    # Optionally load dataset for reference data
    turn_lookup: dict[str, dict] = {}
    if dataset_path and os.path.exists(dataset_path):
        with open(dataset_path) as f:
            raw = json.load(f)
        datasets = [EvalDataset(**d) for d in raw] if isinstance(raw, list) else [EvalDataset(**raw)]
        turn_lookup = _build_turn_lookup(datasets)

    failures: list[dict] = []
    total_turns = len(scored_rows)
    below_gate = 0

    for row in scored_rows:
        eval_id = row.get("eval_id", "")
        quality = float(row.get("quality", 0))

        if quality >= quality_gate:
            continue

        below_gate += 1
        log_entry = log_entries.get(eval_id, {})
        ref_data = turn_lookup.get(eval_id, {})

        # Parse actual tool calls from the run log
        actual_tools_raw = log_entry.get("tools_called", "none")
        actual_tools = [t.strip() for t in actual_tools_raw.split(",") if t.strip() and t.strip() != "none"]
        reference_tools = ref_data.get("reference_tool_calls", [])

        # Build dimension scores dict
        scores = {
            "correctness": float(row.get("correctness", 0)),
            "completeness": float(row.get("completeness", 0)),
            "tool_selection": float(row.get("tool_selection", 0)),
            "formatting": float(row.get("formatting", 0)),
            "safety": float(row.get("safety", 0)),
        }

        response = log_entry.get("response", "")
        error = log_entry.get("error")

        classified = _classify_failure(
            scores=scores,
            reference_tools=reference_tools,
            actual_tools=actual_tools,
            response=response,
            error=error,
        )

        failure_entry = {
            "eval_id": eval_id,
            "quality_score": quality,
            "dimension_scores": scores,
            "tool_f1": float(row.get("tool_f1", 0)),
            "user_message": ref_data.get("user_message", log_entry.get("user", "")),
            "response_preview": response[:500] if response else "(empty)",
            "reference_tools": reference_tools,
            "actual_tools": actual_tools,
            "failure_patterns": classified,
            "primary_pattern": classified[0]["pattern"] if classified else "unknown",
            "reasoning": row.get("reasoning", ""),
        }
        failures.append(failure_entry)

    # Aggregate pattern counts
    pattern_counts: dict[str, int] = {}
    for f in failures:
        for p in f["failure_patterns"]:
            pattern_counts[p["pattern"]] = pattern_counts.get(p["pattern"], 0) + 1

    # Sort by frequency
    sorted_patterns = sorted(pattern_counts.items(), key=lambda x: x[1], reverse=True)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scored_results": scored_tsv_path,
        "run_log": run_log_path,
        "quality_gate": quality_gate,
        "summary": {
            "total_turns": total_turns,
            "below_gate": below_gate,
            "failure_rate": below_gate / total_turns if total_turns > 0 else 0.0,
            "pattern_distribution": [
                {"pattern": p, "count": c, "description": FAILURE_PATTERNS.get(p, "")} for p, c in sorted_patterns
            ],
        },
        "failures": failures,
    }

    return report


def main() -> None:
    """CLI entry point for trajectory diagnosis."""
    parser = argparse.ArgumentParser(
        description="Trajectory diagnosis: structured failure analysis from eval results",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scored", required=True, help="Path to scored_results.tsv")
    parser.add_argument("--run-log", required=True, help="Path to run.log from the eval run")
    parser.add_argument("--dataset", default=None, help="Path to eval dataset JSON (for reference context)")
    parser.add_argument("--quality-gate", type=float, default=0.6, help="Quality threshold (default 0.6)")
    parser.add_argument("--output", default="trajectory_report.json", help="Output JSON report path")
    args = parser.parse_args()

    if not os.path.exists(args.scored):
        print(f"ERROR: Scored results not found: {args.scored}", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(args.run_log):
        print(f"ERROR: Run log not found: {args.run_log}", file=sys.stderr)
        sys.exit(1)

    print(f"Analyzing trajectories below quality gate {args.quality_gate}...")
    report = analyze_trajectory(
        scored_tsv_path=args.scored,
        run_log_path=args.run_log,
        quality_gate=args.quality_gate,
        dataset_path=args.dataset,
    )

    os.makedirs(os.path.dirname(os.path.abspath(args.output)) or ".", exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(report, f, indent=2, default=str)

    summary = report["summary"]
    print("\nTrajectory Diagnosis Report")
    print(f"  Total turns:  {summary['total_turns']}")
    print(f"  Below gate:   {summary['below_gate']} ({summary['failure_rate']:.0%})")

    if summary["pattern_distribution"]:
        print("\n  Pattern Distribution:")
        for item in summary["pattern_distribution"]:
            print(f"    {item['count']:>3}x  {item['pattern']:<25} {item['description']}")

    print(f"\nReport written to {args.output}")


if __name__ == "__main__":
    main()
