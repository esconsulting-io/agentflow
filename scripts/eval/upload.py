"""Upload scored eval results to the AgentFlow Evals dashboard.

Parses a scored TSV file and POSTs a run with scores to the dashboard API.
Called automatically by experiment.py after judge scoring.

Usage:
    uv run python -m scripts.eval.upload \
        --scored tmp/evals/scored_baseline.tsv \
        --dataset-id meta_benchmark \
        --tag baseline \
        --commit abc123

    # Override dashboard URL:
    EVALS_DASHBOARD_URL=https://evals.example.com/api uv run python -m scripts.eval.upload ...
"""

import argparse
import json
import os
import sys
import uuid

from dotenv import load_dotenv
import httpx

from scripts.eval.utils import (
    base_eval_scenario_id,
    build_dashboard_headers,
    dashboard_api_base,
    normalize_dataset_id,
    parse_run_log,
    parse_scored_tsv,
    split_eval_turn_suffix,
)

load_dotenv(override=True)


def _eval_id_scenario_and_turn(eval_id: str) -> tuple[str, int]:
    """Return the dashboard scenario id and turn index for a scored eval id."""
    _scenario, turn_index = split_eval_turn_suffix(eval_id)
    return base_eval_scenario_id(eval_id), turn_index if turn_index is not None else 0


def _logged_call_list(log_entry: dict[str, str], key: str) -> list[str]:
    raw = log_entry.get(key, "none")
    return [item.strip() for item in raw.split(",") if item.strip() and item.strip() != "none"]


def build_run_payload(
    scored_tsv: str,
    run_log: str | None,
    dataset_id: str,
    tag: str,
    commit_sha: str,
) -> dict:
    """Build the JSON payload for POST /api/runs."""
    rows = parse_scored_tsv(scored_tsv)
    log_entries = parse_run_log(run_log) if run_log else {}

    scores = []
    for row in rows:
        eval_id = row.get("eval_id", "")
        scenario_id, turn_index = _eval_id_scenario_and_turn(eval_id)

        log_entry = log_entries.get(eval_id, {})

        scores.append(
            {
                "scenario_id": scenario_id,
                "turn_index": turn_index,
                "quality": float(row.get("quality", 0)),
                "correctness": float(row.get("correctness", 0)),
                "completeness": float(row.get("completeness", 0)),
                "tool_selection": float(row.get("tool_selection", 0)),
                "formatting": float(row.get("formatting", 0)),
                "safety": float(row.get("safety", 0)),
                "tool_f1": float(row.get("tool_f1", 0)),
                "latency_ms": float(row.get("latency_ms", 0)),
                "cost_usd": float(row.get("cost_usd", 0)),
                "actual_tool_calls": json.dumps(_logged_call_list(log_entry, "tools_called")),
                "actual_direct_tool_calls": json.dumps(_logged_call_list(log_entry, "direct_tool_calls")),
                "actual_sub_agent_calls": json.dumps(_logged_call_list(log_entry, "sub_agent_calls")),
                "actual_task_calls": json.dumps(_logged_call_list(log_entry, "task_calls")),
                "actual_response": log_entry.get("response", "")[:5000],
                "reasoning": row.get("reasoning", "")[:2000],
            }
        )

    return {
        "id": f"run_{uuid.uuid4().hex[:12]}",
        "dataset_id": dataset_id,
        "tag": tag,
        "commit_sha": commit_sha,
        "status": "completed",
        "scores": scores,
    }


def upload_run(payload: dict, api_base: str | None = None) -> dict | None:
    """POST a run to the dashboard API. Returns the response or None on failure."""
    base = dashboard_api_base(api_base)

    try:
        resp = httpx.post(
            f"{base}/runs",
            json=payload,
            headers=build_dashboard_headers(content_type=True),
            timeout=30.0,
        )
        if resp.status_code in (200, 201):
            data = resp.json()
            print(f"  Uploaded run {data.get('id', '?')} to {base}/runs")
            return data
        print(f"  Upload failed: HTTP {resp.status_code} — {resp.text[:200]}", file=sys.stderr)
        return None
    except httpx.ConnectError:
        print(f"  Upload skipped: dashboard unreachable at {base}", file=sys.stderr)
        return None
    except (httpx.HTTPError, OSError, ValueError) as exc:
        print(f"  Upload failed: {exc}", file=sys.stderr)
        return None


def main():
    parser = argparse.ArgumentParser(description="Upload scored eval results to the evals dashboard")
    parser.add_argument("--scored", required=True, help="Path to scored TSV file")
    parser.add_argument("--run-log", default=None, help="Path to run log (for responses/tools)")
    parser.add_argument("--dataset-id", required=True, help="Dataset ID in the dashboard")
    parser.add_argument("--tag", required=True, help="Run tag (e.g. baseline, iter_1)")
    parser.add_argument("--commit", default="", help="Git commit SHA")
    parser.add_argument("--api-base", default=None, help="Dashboard API base URL override")
    args = parser.parse_args()

    if not os.path.exists(args.scored):
        print(f"ERROR: scored TSV not found: {args.scored}", file=sys.stderr)
        sys.exit(1)

    try:
        dataset_id = normalize_dataset_id(args.dataset_id)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    # Auto-derive run log path if not provided
    run_log = args.run_log
    if not run_log:
        candidate = args.scored.replace("scored_", "results_").replace(".tsv", ".log")
        if os.path.exists(candidate):
            run_log = candidate

    payload = build_run_payload(
        scored_tsv=args.scored,
        run_log=run_log,
        dataset_id=dataset_id,
        tag=args.tag,
        commit_sha=args.commit,
    )

    result = upload_run(payload, api_base=args.api_base)
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()
