"""Upload scored eval results to the AgentFlow Evals dashboard.

Parses a scored TSV file and POSTs a run with scores to the dashboard API.
Called automatically by experiment.py after judge scoring.

Usage:
    python -m scripts.eval.upload \
        --scored eval_datasets/scored_baseline.tsv \
        --dataset-id meta_benchmark \
        --tag baseline \
        --commit abc123

    # Override dashboard URL:
    EVALS_DASHBOARD_URL=https://evals.example.com/api python -m scripts.eval.upload ...
"""

import argparse
import json
import os
import sys
import uuid

import httpx
from dotenv import load_dotenv

load_dotenv(override=True)

DASHBOARD_API = os.environ.get("EVALS_DASHBOARD_URL", "https://agentflow-evals.syncly-prod.workers.dev/api")


def _parse_scored_tsv(path: str) -> list[dict]:
    """Parse a scored TSV into a list of row dicts."""
    rows = []
    with open(path) as f:
        header = f.readline().strip().split("\t")
        for line in f:
            values = line.strip().split("\t")
            if len(values) >= len(header):
                rows.append(dict(zip(header, values, strict=False)))
    return rows


def _parse_run_log(log_path: str) -> dict[str, dict]:
    """Parse run.log to extract actual_response and actual_tool_calls per turn."""
    import re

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


def build_run_payload(
    scored_tsv: str,
    run_log: str | None,
    dataset_id: str,
    tag: str,
    commit_sha: str,
) -> dict:
    """Build the JSON payload for POST /api/runs."""
    rows = _parse_scored_tsv(scored_tsv)
    log_entries = _parse_run_log(run_log) if run_log else {}

    scores = []
    for row in rows:
        eval_id = row.get("eval_id", "")
        # eval_id format: scenario_id_tN
        if "_t" in eval_id:
            last_t = eval_id.rfind("_t")
            scenario_id = eval_id[:last_t]
            turn_index = int(eval_id[last_t + 2 :])
        else:
            scenario_id = eval_id
            turn_index = 0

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
                "actual_tool_calls": json.dumps(log_entry.get("tools_called", "none").split(", ")),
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


def _build_headers() -> dict[str, str]:
    """Build request headers including Cloudflare Access service token if configured."""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    cf_client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    cf_client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if cf_client_id and cf_client_secret:
        headers["CF-Access-Client-Id"] = cf_client_id
        headers["CF-Access-Client-Secret"] = cf_client_secret
    return headers


def upload_run(payload: dict, api_base: str | None = None) -> dict | None:
    """POST a run to the dashboard API. Returns the response or None on failure."""
    base = api_base or DASHBOARD_API

    try:
        resp = httpx.post(f"{base}/runs", json=payload, headers=_build_headers(), timeout=30.0)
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

    # Auto-derive run log path if not provided
    run_log = args.run_log
    if not run_log:
        candidate = args.scored.replace("scored_", "results_").replace(".tsv", ".log")
        if os.path.exists(candidate):
            run_log = candidate

    payload = build_run_payload(
        scored_tsv=args.scored,
        run_log=run_log,
        dataset_id=args.dataset_id,
        tag=args.tag,
        commit_sha=args.commit,
    )

    result = upload_run(payload, api_base=args.api_base)
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()
