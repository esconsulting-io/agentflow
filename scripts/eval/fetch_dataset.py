"""Fetch eval datasets from the Cloudflare evals worker and emit replay JSON.

Usage:
    uv run python -m scripts.eval.fetch_dataset \
      --dataset-id automated_evals \
      --output eval_datasets/scheduled/dataset_automated_evals.json

    uv run python -m scripts.eval.fetch_dataset \
      --dataset-id automated_evals \
      --scenario-id eval_records_lookup \
      --output eval_datasets/scheduled/dataset_eval_records_lookup.json
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from dotenv import load_dotenv
import httpx

load_dotenv(override=True)

DEFAULT_DASHBOARD_API = "https://agentflow-evals.syncly-prod.workers.dev/api"


def _build_headers() -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    cf_client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    cf_client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if cf_client_id and cf_client_secret:
        headers["CF-Access-Client-Id"] = cf_client_id
        headers["CF-Access-Client-Secret"] = cf_client_secret
    return headers


def _parse_tool_calls(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
        return []
    return []


def _to_float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_turn(turn: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_message": str(turn.get("user_message") or ""),
        "reference_response": str(turn.get("reference_response") or ""),
        "reference_tool_calls": _parse_tool_calls(turn.get("reference_tool_calls")),
        "reference_sub_agent_calls": _parse_tool_calls(turn.get("reference_sub_agent_calls")),
        "reference_direct_tool_calls": _parse_tool_calls(turn.get("reference_direct_tool_calls")),
        "reference_task_calls": _parse_tool_calls(turn.get("reference_task_calls")),
        "reference_cost": _to_float_or_none(turn.get("reference_cost")),
        "reference_latency_ms": _to_float_or_none(turn.get("reference_latency_ms")),
        "reference_model": turn.get("reference_model"),
    }


def _normalize_scenario(detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(detail.get("id") or ""),
        "source_conversation_id": str(detail.get("source_conversation_id") or "imported"),
        "agent": str(detail.get("agent") or "MainAgent"),
        "turns": [_normalize_turn(turn) for turn in detail.get("turns") or []],
    }


def _fetch_json(
    client: httpx.Client,
    api_base: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
) -> Any:
    resp = client.get(f"{api_base}{path}", params=params, headers=_build_headers(), timeout=30.0)
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        snippet = exc.response.text[:200].replace("\n", " ")
        raise RuntimeError(f"GET {path} failed: HTTP {exc.response.status_code} — {snippet}") from exc
    return resp.json()


def _collect_scenario_ids(scenarios: list[Any]) -> list[str]:
    scenario_ids: list[str] = []
    for scenario in scenarios:
        scenario_id = str((scenario or {}).get("id") or "").strip()
        if scenario_id:
            scenario_ids.append(scenario_id)
    return scenario_ids


def fetch_dataset(dataset_id: str, api_base: str, scenario_id: str | None = None) -> list[dict[str, Any]]:
    dataset_id = dataset_id.strip()
    if not dataset_id:
        raise ValueError("dataset_id must be non-empty")
    scenario_id = scenario_id.strip() if scenario_id else None

    with httpx.Client() as client:
        scenarios = _fetch_json(client, api_base, "/scenarios", params={"dataset_id": dataset_id})
        if not isinstance(scenarios, list):
            raise RuntimeError("Unexpected scenarios response from eval dashboard")

        scenario_ids = _collect_scenario_ids(scenarios)
        if scenario_id:
            if scenario_id not in scenario_ids:
                available = ", ".join(scenario_ids[:10]) if scenario_ids else "<none>"
                raise ValueError(
                    f"scenario_id={scenario_id!r} was not found in dataset_id={dataset_id!r}. "
                    f"Available scenarios: {available}"
                )
            scenario_ids = [scenario_id]

        normalized: list[dict[str, Any]] = []
        for current_scenario_id in scenario_ids:
            detail = _fetch_json(client, api_base, "/scenarios", params={"id": current_scenario_id})
            if not isinstance(detail, dict):
                continue
            normalized_scenario = _normalize_scenario(detail)
            if normalized_scenario["id"] and normalized_scenario["turns"]:
                normalized.append(normalized_scenario)

    return normalized


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch an eval dataset from Cloudflare dashboard API")
    parser.add_argument("--dataset-id", required=True, help="Dataset ID in eval dashboard (e.g. automated_evals)")
    parser.add_argument(
        "--scenario-id",
        default=None,
        help="Optional scenario ID to fetch (when set, only this scenario is emitted)",
    )
    parser.add_argument("--output", required=True, help="Output JSON path compatible with scripts.eval.run")
    parser.add_argument(
        "--api-base",
        default=os.environ.get("EVALS_DASHBOARD_URL", DEFAULT_DASHBOARD_API),
        help="Eval dashboard API base (default: EVALS_DASHBOARD_URL env var)",
    )
    args = parser.parse_args()

    api_base = args.api_base.rstrip("/")
    output_path = Path(args.output)

    try:
        dataset = fetch_dataset(args.dataset_id, api_base, scenario_id=args.scenario_id)
    except (RuntimeError, ValueError, httpx.HTTPError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    if not dataset:
        scope = f"dataset_id={args.dataset_id}"
        if args.scenario_id:
            scope += f" scenario_id={args.scenario_id}"
        print(f"ERROR: no scenarios found for {scope}", file=sys.stderr)
        sys.exit(1)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(dataset, indent=2), encoding="utf-8")
    scope = f"dataset_id={args.dataset_id}"
    if args.scenario_id:
        scope += f" scenario_id={args.scenario_id}"
    print(f"Fetched {scope} scenarios={len(dataset)} -> {output_path}")


if __name__ == "__main__":
    main()
