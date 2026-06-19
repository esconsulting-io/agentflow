"""Shared parsing utilities for the eval pipeline."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
from typing import Any

from dotenv import load_dotenv
import httpx

from scripts.eval.models import EvalDataset

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVAL_ARTIFACT_DIR = str(PROJECT_ROOT / "tmp" / "evals")
DEFAULT_DASHBOARD_API = os.environ.get("EVALS_DASHBOARD_URL", "https://agentflow-evals.syncly-prod.workers.dev/api")

load_dotenv(PROJECT_ROOT / ".env", override=True)

_RUN_LOG_FIELDS = {
    "agent_id",
    "agent_name",
    "model",
    "tag",
    "user",
    "tools_called",
    "direct_tool_calls",
    "sub_agent_calls",
    "task_calls",
    "root_agent_name",
    "turn_target_agent_name",
    "response_length",
    "latency_ms",
    "cost_usd",
    "tokens_in",
    "tokens_out",
    "error",
    "response",
}

_REFERENCE_CALL_FIELDS = (
    "reference_tool_calls",
    "reference_sub_agent_calls",
    "reference_direct_tool_calls",
    "reference_task_calls",
)
_EVAL_ROOT_SUFFIX_RE = re.compile(r"__root_[a-zA-Z0-9-]+$")
_EVAL_TURN_SUFFIX_RE = re.compile(r"_t(?P<turn_index>\d+)$")


def strip_eval_root_suffix(scenario_id: str) -> str:
    """Strip the all-agent replay root suffix without altering scenario ids."""
    return _EVAL_ROOT_SUFFIX_RE.sub("", scenario_id)


def split_eval_turn_suffix(eval_id: str) -> tuple[str, int | None]:
    """Split a scored eval id into its scenario portion and optional turn index."""
    match = _EVAL_TURN_SUFFIX_RE.search(eval_id)
    if match is None:
        return eval_id, None
    return eval_id[: match.start()], int(match.group("turn_index"))


def base_eval_scenario_id(eval_id: str) -> str:
    """Return the dashboard scenario id for a scored eval id."""
    scenario, _turn_index = split_eval_turn_suffix(eval_id)
    return strip_eval_root_suffix(scenario)


def default_eval_artifact_dir() -> str:
    """Return the default directory for local eval artifacts."""
    return DEFAULT_EVAL_ARTIFACT_DIR


def default_eval_history_path() -> str:
    """Return the default local history path for eval summaries."""
    return str(Path(DEFAULT_EVAL_ARTIFACT_DIR) / "history.tsv")


def dashboard_api_base(api_base: str | None = None) -> str:
    """Return the configured evals dashboard API base URL."""
    return (api_base or os.environ.get("EVALS_DASHBOARD_URL") or DEFAULT_DASHBOARD_API).rstrip("/")


def build_dashboard_headers(*, content_type: bool = False) -> dict[str, str]:
    """Build dashboard request headers, including Cloudflare Access credentials when configured."""
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = "application/json"

    cf_client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    cf_client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if cf_client_id and cf_client_secret:
        headers["CF-Access-Client-Id"] = cf_client_id
        headers["CF-Access-Client-Secret"] = cf_client_secret
    return headers


def normalize_dataset_id(dataset_id: str) -> str:
    """Validate that the dataset identifier is a remote CF dataset id, not a local file path."""
    normalized = dataset_id.strip()
    if not normalized:
        raise ValueError("Dataset id is required.")

    looks_like_path = (
        normalized.endswith(".json")
        or normalized.endswith(".tsv")
        or normalized.endswith(".log")
        or normalized.startswith(".")
        or normalized.startswith("/")
        or os.path.exists(normalized)
        or os.path.sep in normalized
    )
    if looks_like_path:
        raise ValueError(
            "Eval datasets must come from the hosted Cloudflare dashboard. "
            f"Pass a remote dataset id like 'meta_benchmark', not '{dataset_id}'."
        )
    return normalized


def _dashboard_get(
    client: httpx.Client,
    path: str,
    *,
    params: dict[str, str] | None = None,
) -> Any:
    """GET JSON from the evals dashboard with consistent error handling."""
    try:
        resp = client.get(path, params=params)
    except httpx.ConnectError as exc:
        raise ValueError(f"Evals dashboard unreachable at {client.base_url!s}") from exc
    except httpx.HTTPError as exc:
        raise ValueError(f"Dashboard request failed for {path}: {exc}") from exc

    if resp.status_code == 404:
        details = ""
        with contextlib.suppress(ValueError):
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                details = f" — {data['error']}"
        raise ValueError(f"Dashboard resource not found for {path}{details}")

    if resp.status_code != 200:
        raise ValueError(f"Dashboard request failed for {path}: HTTP {resp.status_code} — {resp.text[:200]}")

    try:
        return resp.json()
    except ValueError as exc:
        raise ValueError(f"Dashboard returned invalid JSON for {path}") from exc


def _normalize_reference_call_list(value: Any, field_name: str) -> list[str]:
    """Normalize reference call lists from dashboard payloads."""
    if value in (None, "", "null"):
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            return [part.strip() for part in stripped.split(",") if part.strip()]
        if isinstance(decoded, list):
            return [str(item) for item in decoded if str(item).strip()]
        return []
    raise ValueError(f"Unsupported {field_name} payload: {value!r}")


def _normalize_reference_tool_calls(value: Any) -> list[str]:
    """Normalize reference tool calls from either JSON strings or already-parsed lists."""
    return _normalize_reference_call_list(value, "reference_tool_calls")


def _normalize_eval_dataset(payload: dict[str, Any]) -> EvalDataset:
    """Convert a dashboard scenario payload into the local EvalDataset model."""
    turns = []
    for raw_turn in payload.get("turns", []):
        turn_payload = dict(raw_turn)
        for field_name in _REFERENCE_CALL_FIELDS:
            turn_payload[field_name] = _normalize_reference_call_list(turn_payload.get(field_name), field_name)
        turns.append(turn_payload)

    return EvalDataset(
        id=payload["id"],
        source_conversation_id=payload.get("source_conversation_id") or payload.get("dataset_id") or "unknown",
        agent=payload.get("agent", "MainAgent"),
        turns=turns,
    )


def list_remote_scenarios(dataset_id: str, *, api_base: str | None = None) -> list[dict[str, Any]]:
    """List remote scenario metadata for a dataset id from the hosted evals dashboard."""
    normalized_id = normalize_dataset_id(dataset_id)
    with httpx.Client(
        base_url=dashboard_api_base(api_base),
        headers=build_dashboard_headers(),
        follow_redirects=True,
        timeout=30.0,
    ) as client:
        payload = _dashboard_get(client, "/scenarios", params={"dataset_id": normalized_id})

    if not isinstance(payload, list):
        raise ValueError(f"Unexpected scenario list payload for dataset '{normalized_id}'")
    if not payload:
        raise ValueError(f"No scenarios found in remote dataset '{normalized_id}'")
    return payload


def fetch_remote_scenario(scenario_id: str, *, api_base: str | None = None) -> EvalDataset:
    """Fetch one remote scenario definition from the hosted evals dashboard."""
    with httpx.Client(
        base_url=dashboard_api_base(api_base),
        headers=build_dashboard_headers(),
        follow_redirects=True,
        timeout=30.0,
    ) as client:
        payload = _dashboard_get(client, "/scenarios", params={"id": scenario_id})

    if not isinstance(payload, dict):
        raise ValueError(f"Unexpected scenario payload for '{scenario_id}'")
    return _normalize_eval_dataset(payload)


def load_eval_scenarios(dataset_id: str, scenario_ids: list[str] | None = None) -> list[EvalDataset]:
    """Load eval scenarios from the hosted Cloudflare dataset source of truth."""
    normalized_dataset_id = normalize_dataset_id(dataset_id)
    scenario_summaries = list_remote_scenarios(normalized_dataset_id)
    requested_ids = list(dict.fromkeys(scenario_ids or []))

    if requested_ids:
        available_ids = {summary["id"] for summary in scenario_summaries}
        missing = [scenario_id for scenario_id in requested_ids if scenario_id not in available_ids]
        if missing:
            raise ValueError(f"Unknown scenario id(s) for dataset '{normalized_dataset_id}': {', '.join(missing)}")
        scenario_ids_to_fetch = requested_ids
    else:
        scenario_ids_to_fetch = [summary["id"] for summary in scenario_summaries]

    return [fetch_remote_scenario(scenario_id) for scenario_id in scenario_ids_to_fetch]


def filter_eval_scenarios(datasets: list[EvalDataset], scenario_ids: list[str] | None = None) -> list[EvalDataset]:
    """Return datasets matching the requested scenario ids, preserving file order."""
    if not scenario_ids:
        return datasets

    requested = list(dict.fromkeys(scenario_ids))
    requested_set = set(requested)
    filtered = [ds for ds in datasets if ds.id in requested_set]
    found_ids = {ds.id for ds in filtered}
    missing = [scenario_id for scenario_id in requested if scenario_id not in found_ids]
    if missing:
        available = ", ".join(ds.id for ds in datasets)
        raise ValueError(
            "Unknown scenario id(s): "
            + ", ".join(missing)
            + (f". Available scenarios: {available}" if available else ".")
        )
    return filtered


def parse_scored_tsv(path: str) -> list[dict]:
    """Parse a scored TSV file into a list of row dicts."""
    rows = []
    with open(path, encoding="utf-8") as f:
        header = f.readline().strip().split("\t")
        for line in f:
            values = line.strip().split("\t")
            if len(values) >= len(header):
                rows.append(dict(zip(header, values, strict=False)))
    return rows


def parse_run_log(log_path: str) -> dict[str, dict]:
    """Parse run.log into a dict keyed by eval_id_tN with full entry data."""
    entries: dict[str, dict] = {}
    if not os.path.exists(log_path):
        return entries

    with open(log_path, encoding="utf-8") as f:
        content = f.read()

    blocks = re.split(r"^--- (\S+) ---$", content, flags=re.MULTILINE)
    i = 1
    while i < len(blocks) - 1:
        entry_id = blocks[i].strip()
        body = blocks[i + 1].strip()
        entry: dict[str, str] = {}
        current_key: str | None = None
        for line in body.split("\n"):
            if line.startswith("---"):
                break
            if ": " in line:
                k, v = line.split(": ", 1)
                key = k.strip()
                if key in _RUN_LOG_FIELDS:
                    entry[key] = v.strip()
                    current_key = key
                    continue
            if current_key:
                entry[current_key] = f"{entry[current_key]}\n{line}".strip()
        entries[entry_id] = entry
        i += 2

    return entries
