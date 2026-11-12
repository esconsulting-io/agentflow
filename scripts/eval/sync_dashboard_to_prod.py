"""One-shot sync of local evals dashboard data to production."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import quote

from dotenv import load_dotenv
import httpx

from scripts.eval.utils import build_dashboard_headers

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env", override=True)

DEFAULT_LOCAL = "http://localhost:8787/api"


def _token_from_prod_bundle(prod_base: str) -> str | None:
    """Resolve the build-time browser token when EVALS_API_TOKEN is not configured locally."""
    access_headers = build_dashboard_headers()
    if not access_headers.get("CF-Access-Client-Id") or not access_headers.get("CF-Access-Client-Secret"):
        return None

    try:
        with httpx.Client(
            base_url=prod_base.rstrip("/").removesuffix("/api"),
            headers=access_headers,
            timeout=30.0,
            follow_redirects=True,
        ) as client:
            index = client.get("/").raise_for_status().text
            match = re.search(r'assets/index-[^"]+\.js', index)
            if not match:
                return None
            bundle = client.get(f"/{match.group(0)}").raise_for_status().text
    except httpx.HTTPError:
        return None

    token_match = re.search(r"\bna=`([^`]+)`", bundle)
    if not token_match:
        return None
    token = token_match.group(1).strip()
    return token or None


def _resolve_prod_write_headers(prod_base: str) -> dict[str, str]:
    headers = build_dashboard_headers(content_type=True)
    if headers.get("Authorization"):
        return headers

    token = os.environ.get("EVALS_API_TOKEN", "").strip() or _token_from_prod_bundle(prod_base)
    if token:
        headers["Authorization"] = f"Bearer {token}"
        return headers

    raise RuntimeError(
        "Production writes require EVALS_API_TOKEN and/or Cloudflare Access credentials. "
        "Set them in agentflow/.env before running this script."
    )


def _parse_tool_calls(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return []


def _normalize_turn(turn: dict) -> dict:
    return {
        "user_message": turn.get("user_message") or "",
        "reference_response": turn.get("reference_response") or "",
        "reference_tool_calls": _parse_tool_calls(turn.get("reference_tool_calls")),
        "reference_cost": turn.get("reference_cost"),
        "reference_latency_ms": turn.get("reference_latency_ms"),
        "reference_model": turn.get("reference_model"),
    }


def _normalize_scenario(detail: dict) -> dict:
    tags = detail.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    return {
        "id": detail["id"],
        "source_conversation_id": detail.get("source_conversation_id") or "imported",
        "agent": detail.get("agent") or "MainAgent",
        "tags": tags,
        "turns": [_normalize_turn(turn) for turn in (detail.get("turns") or [])],
    }


def _score_payload(score: dict) -> dict:
    return {
        "scenario_id": score["scenario_id"],
        "turn_index": int(score.get("turn_index", 0)),
        "run_index": int(score.get("run_index", 0)),
        "quality": float(score.get("quality", 0)),
        "correctness": float(score.get("correctness", 0)),
        "completeness": float(score.get("completeness", 0)),
        "tool_selection": float(score.get("tool_selection", 0)),
        "formatting": float(score.get("formatting", 0)),
        "safety": float(score.get("safety", 0)),
        "passed": bool(score.get("passed") is True or score.get("passed") == 1),
        "primary_failure": score.get("primary_failure") or "",
        "verdict": score.get("verdict") or "",
        "tool_f1": score.get("tool_f1"),
        "latency_ms": float(score.get("latency_ms", 0)),
        "cost_usd": float(score.get("cost_usd", 0)),
        "tokens_in": int(score.get("tokens_in") or 0),
        "tokens_out": int(score.get("tokens_out") or 0),
        "actual_tool_calls": score.get("actual_tool_calls") or "[]",
        "actual_direct_tool_calls": score.get("actual_direct_tool_calls") or "[]",
        "actual_sub_agent_calls": score.get("actual_sub_agent_calls") or "[]",
        "actual_task_calls": score.get("actual_task_calls") or "[]",
        "actual_response": score.get("actual_response") or "",
        "critique": score.get("reasoning") or score.get("critique") or "",
        "error": score.get("error") or "",
    }


def sync_datasets(local: httpx.Client, prod: httpx.Client, *, skip: set[str]) -> None:
    datasets = local.get("/datasets").json()
    print(f"Local datasets: {len(datasets)}")

    for dataset in datasets:
        dataset_id = dataset["id"]
        if dataset_id.startswith("_") or dataset_id in skip:
            continue

        print(f"\n=== Dataset {dataset_id} ({dataset.get('name')}) ===")
        summaries = local.get("/scenarios", params={"dataset_id": dataset_id}).json()
        scenarios = []
        for index, summary in enumerate(summaries, 1):
            detail = local.get("/scenarios", params={"id": summary["id"]}).json()
            scenarios.append(_normalize_scenario(detail))
            if index % 25 == 0:
                print(f"  fetched {index}/{len(summaries)} scenarios")

        payload = {
            "dataset_id": dataset_id,
            "dataset_name": dataset.get("name") or dataset_id,
            "sync_membership": True,
            "scenarios": scenarios,
        }
        response = prod.post("/import", json=payload)
        if response.status_code not in (200, 201):
            raise RuntimeError(f"Import failed for {dataset_id}: HTTP {response.status_code} — {response.text[:300]}")
        result = response.json()
        print(f"  imported {result.get('scenarioCount')} scenarios, {result.get('turnCount')} turns")


def sync_runs(
    local: httpx.Client,
    prod: httpx.Client,
    *,
    skip_existing: bool,
) -> None:
    local_runs = local.get("/runs").json()
    prod_runs = prod.get("/runs").json()
    prod_ids = {run["id"] for run in prod_runs}
    prod_tags = {(run["dataset_id"], run["tag"]) for run in prod_runs}

    print(f"\nLocal runs: {len(local_runs)} | Prod runs before: {len(prod_runs)}")

    for run in local_runs:
        run_id = run["id"]
        tag = run["tag"]
        dataset_id = run["dataset_id"]

        if skip_existing and run_id in prod_ids:
            print(f"  skip existing id {run_id} ({tag})")
            continue
        if skip_existing and (dataset_id, tag) in prod_tags:
            print(f"  skip existing tag {dataset_id}/{tag}")
            continue

        print(f"\n=== Run {run_id} ({dataset_id}/{tag}) ===")
        detail = local.get("/runs", params={"id": run_id}).json()
        scores = [_score_payload(score) for score in detail.get("scores", [])]
        traces = detail.get("traces") or []

        payload = {
            "id": run_id,
            "dataset_id": dataset_id,
            "tag": tag,
            "commit_sha": detail.get("commit_sha") or "",
            "status": "running",
            "model": detail.get("model") or "",
            "cached_tokens": int(detail.get("cached_tokens") or 0),
            "cache_write_tokens": int(detail.get("cache_write_tokens") or 0),
            "scores": scores,
        }
        response = prod.post("/runs", json=payload)
        if response.status_code not in (200, 201):
            raise RuntimeError(f"Run create failed for {run_id}: HTTP {response.status_code} — {response.text[:300]}")

        uploaded = 0
        for trace_meta in traces:
            scenario_id = trace_meta["scenario_id"]
            turn_index = int(trace_meta["turn_index"])
            run_index = int(trace_meta["run_index"])
            trace_path = f"/runs/{quote(run_id, safe='')}/traces/{quote(scenario_id, safe='')}/{turn_index}/{run_index}"
            trace_body = local.get(trace_path).content
            put_resp = prod.put(trace_path, content=trace_body, headers={"Content-Type": "application/json"})
            if put_resp.status_code not in (200, 201):
                raise RuntimeError(
                    f"Trace upload failed for {run_id} {scenario_id}: "
                    f"HTTP {put_resp.status_code} — {put_resp.text[:200]}"
                )
            uploaded += 1
            if uploaded % 25 == 0:
                print(f"  uploaded {uploaded}/{len(traces)} traces")

        patch_resp = prod.patch("/runs", params={"id": run_id}, json={"status": "completed"})
        if patch_resp.status_code not in (200, 204):
            raise RuntimeError(
                f"Run complete failed for {run_id}: HTTP {patch_resp.status_code} — {patch_resp.text[:200]}"
            )
        print(f"  uploaded {uploaded} traces, marked completed")


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync local evals dashboard data to production")
    parser.add_argument("--local-base", default=os.environ.get("EVALS_LOCAL_DASHBOARD_URL", DEFAULT_LOCAL))
    parser.add_argument(
        "--prod-base",
        default=os.environ.get("EVALS_DASHBOARD_URL"),
        help="Target dashboard API base (default: EVALS_DASHBOARD_URL env var)",
    )
    parser.add_argument("--datasets-only", action="store_true")
    parser.add_argument("--runs-only", action="store_true")
    parser.add_argument("--skip-dataset", action="append", default=[], help="Dataset id to skip")
    parser.add_argument(
        "--skip-existing-runs",
        action="store_true",
        default=True,
        help="Skip runs already present in prod by id or (dataset_id, tag)",
    )
    args = parser.parse_args()
    if not args.prod_base:
        parser.error("--prod-base or EVALS_DASHBOARD_URL is required")

    try:
        prod_headers = _resolve_prod_write_headers(args.prod_base)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    with (
        httpx.Client(base_url=args.local_base.rstrip("/"), timeout=120.0) as local,
        httpx.Client(
            base_url=args.prod_base.rstrip("/"),
            headers=prod_headers,
            timeout=120.0,
            follow_redirects=True,
        ) as prod,
    ):
        try:
            local.get("/health").raise_for_status()
        except httpx.HTTPError as exc:
            print(f"ERROR: Local dashboard not reachable at {args.local_base}: {exc}", file=sys.stderr)
            sys.exit(1)

        if not args.runs_only:
            sync_datasets(local, prod, skip=set(args.skip_dataset))
        if not args.datasets_only:
            sync_runs(local, prod, skip_existing=args.skip_existing_runs)

    print("\n=== Sync complete ===")


if __name__ == "__main__":
    main()
