"""Shared parsing utilities for the eval pipeline."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

from dotenv import load_dotenv
import httpx
from pydantic import ValidationError

from framework.security.redaction import redact_text, redact_value
from framework.tools.result_bounding import MAX_RESULT_DEPTH
from scripts.eval.models import EvalDataset

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVAL_ARTIFACT_DIR = str(PROJECT_ROOT / "tmp" / "evals")
LOCAL_DATASET_NAMESPACE = "local/"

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

_EVAL_ROOT_SUFFIX_RE = re.compile(r"__root_[a-zA-Z0-9-]+$")
_EVAL_TURN_SUFFIX_RE = re.compile(r"(?<!__root)_t(?P<turn_index>\d+)$")
_ARTIFACT_MARKER_RE = re.compile(r"<artifact-marker\b[^>]*?/>")
_ARTIFACT_MARKER_TYPE_RE = re.compile(r'\btype="([^"]+)"')
_ARTIFACT_MARKER_ID_RE = re.compile(r'\bid="([^"]+)"')


def extract_artifact_marker_refs(text: str) -> list[tuple[str, str]]:
    """Return unique ``(type, id)`` pairs from artifact markers."""
    seen: set[str] = set()
    refs: list[tuple[str, str]] = []
    for match in _ARTIFACT_MARKER_RE.finditer(text):
        marker = match.group(0)
        type_match = _ARTIFACT_MARKER_TYPE_RE.search(marker)
        id_match = _ARTIFACT_MARKER_ID_RE.search(marker)
        if type_match is None or id_match is None or id_match.group(1) in seen:
            continue
        artifact_id = id_match.group(1)
        seen.add(artifact_id)
        refs.append((type_match.group(1), artifact_id))
    return refs


def strip_artifact_markers(text: str) -> str:
    """Remove artifact marker tags while preserving surrounding prose."""
    return _ARTIFACT_MARKER_RE.sub("", text).strip()


def _artifact_result_delta_from_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Return an ``artifact_result_delta`` payload from a raw or wrapped SSE event."""
    if not isinstance(event, dict):
        return None
    if event.get("type") == "artifact_result_delta" and isinstance(event.get("artifact_id"), str):
        return event
    content = event.get("content")
    if isinstance(content, dict) and content.get("type") == "artifact_result_delta":
        return content
    return None


def _body_looks_like_sendable_email(text: str) -> bool:
    """Return True when text looks like a sendable email, not internal notes."""
    stripped = text.lstrip()
    if stripped.startswith(("- ", "* ", "• ")):
        return False
    lower = stripped.lower()
    return lower.startswith(("hi ", "hello ", "hey ", "dear ", "hi,", "hello,", "hey,", "dear,")) or (
        "\nbest" in lower or "\nthanks" in lower
    )


def _preferred_email_body(*candidates: Any) -> str | None:
    """Prefer a sendable email body over a later notes stub."""
    email_bodies = [
        text.strip()
        for text in candidates
        if isinstance(text, str) and text.strip() and _body_looks_like_sendable_email(text)
    ]
    if email_bodies:
        return max(email_bodies, key=len)
    return None


def _artifact_delta_score(artifact_content: dict[str, Any], state: dict[str, Any]) -> int:
    """Rank streamed artifact snapshots; higher is more complete.

    A sendable email body outranks ``complete`` status so a later notes stub
    cannot replace a draft that already streamed ``Hi … / Best``.
    """
    score = 0
    status = state.get("stream_status")
    if status == "complete":
        score += 100
    elif status == "error":
        score -= 500
    body = artifact_content.get("body")
    if isinstance(body, str):
        score += len(body)
        if _body_looks_like_sendable_email(body):
            score += 2000
    score += sum(1 for value in artifact_content.values() if value not in (None, "", {}, []))
    return score


def extract_artifact_content_from_events(events: list[dict[str, Any]], artifact_id: str) -> dict[str, Any] | None:
    """Return the most complete artifact content snapshot from streamed eval events."""
    snapshot = extract_artifact_snapshot_from_events(events, artifact_id)
    if snapshot is None:
        return None
    content = snapshot.get("content")
    return content if isinstance(content, dict) else None


def extract_artifact_snapshot_from_events(events: list[dict[str, Any]], artifact_id: str) -> dict[str, Any] | None:
    """Return the best artifact snapshot (content/state/preview) from streamed eval events."""
    best: dict[str, Any] | None = None
    best_score = -1
    email_bodies: list[str] = []
    for event in events:
        content = _artifact_result_delta_from_event(event)
        if content is None or content.get("artifact_id") != artifact_id:
            continue
        artifact_content = content.get("content")
        if not isinstance(artifact_content, dict):
            artifact_content = {}
        state = content.get("state")
        if not isinstance(state, dict):
            state = {}
        preview = content.get("preview")
        if not isinstance(preview, dict):
            preview = None
        preferred = _preferred_email_body(
            artifact_content.get("body"),
            None if preview is None else preview.get("preview"),
        )
        if preferred:
            email_bodies.append(preferred)
        score = _artifact_delta_score(artifact_content, state)
        if score > best_score:
            best_score = score
            best = {
                "content": artifact_content,
                "state": state,
                "preview": preview,
            }
    if best is None:
        return None
    best_email_body = _preferred_email_body(*email_bodies)
    current_body = best["content"].get("body") if isinstance(best.get("content"), dict) else None
    if best_email_body and current_body != best_email_body:
        best["content"] = {**best["content"], "body": best_email_body}
        preview = best.get("preview")
        if isinstance(preview, dict):
            best["preview"] = {**preview, "preview": best_email_body}
    return best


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


def dashboard_scenario_id(eval_id: str) -> str:
    """Map a replay eval id to the scenario id stored in the evals dashboard."""
    scenario_id = base_eval_scenario_id(eval_id)
    if not scenario_id.startswith(LOCAL_DATASET_NAMESPACE):
        return scenario_id
    remainder = scenario_id[len(LOCAL_DATASET_NAMESPACE) :]
    if "/" not in remainder:
        return scenario_id
    return remainder.split("/", 1)[1]


def disambiguated_dashboard_scenario_id(eval_id: str, *, max_len: int = 64) -> str:
    """Return a dashboard-safe scenario id when multiple agent roots share one scenario."""
    scenario_part, _turn = split_eval_turn_suffix(eval_id)
    root_match = _EVAL_ROOT_SUFFIX_RE.search(scenario_part)
    if not root_match:
        return dashboard_scenario_id(eval_id)[:max_len]

    base = dashboard_scenario_id(strip_eval_root_suffix(scenario_part))
    root_slug = scenario_part[root_match.start() + len("__root_") :]
    candidate = f"{base}__{root_slug}"
    if len(candidate) <= max_len:
        return candidate
    budget = max(max_len - len(base) - 2, 1)
    return f"{base}__{root_slug[:budget]}"


def run_log_key(eval_id: str, run_index: int) -> str:
    """Compose the run-log block id for a replay of `eval_id` at `run_index`.

    `--repeat N` replays each turn N times. The results/scored TSV keeps a stable
    `eval_id` (so `base_eval_scenario_id` / `resolve_reference_for_eval_id` resolve
    references unchanged) and carries `run_index` in a separate column. The run log,
    however, stores one full response per replay, so its block id must disambiguate
    the runs. The `#run` separator never appears in eval ids (they are slugified to
    `[a-z0-9-]` plus the `_t<turn>` suffix), so it cannot collide with a real id.
    """
    return f"{eval_id}#run{run_index}"


_GUARDRAIL_BLOCKED_STATUSES = frozenset({"blocked"})


def trace_log_key(scenario_id: str, turn_index: int, run_index: int) -> str:
    """Compose the trace/run-log lookup key for one replayed turn."""
    return run_log_key(f"{scenario_id}_t{turn_index}", run_index)


def parse_trace_log(traces_path: str) -> dict[str, dict]:
    """Parse results.traces.jsonl into a dict keyed like the run log."""
    entries: dict[str, dict] = {}
    if not os.path.exists(traces_path):
        return entries

    with open(traces_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            scenario_id = record.get("scenario_id")
            turn_index = record.get("turn_index")
            run_index = record.get("run_index")
            if not isinstance(scenario_id, str) or turn_index is None or run_index is None:
                continue
            key = trace_log_key(scenario_id, int(turn_index), int(run_index))
            entries[key] = record
    return entries


def assess_cache_hydration(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify cache hydration against the explicit summary contract.

    This is a policy signal, not a judgment that the full result was
    semantically necessary. A hydration is policy-justified when it uses a
    cache ID from an earlier result explicitly labeled "lossy". Complete
    summaries make hydration needless; unlabeled sources remain unknown so
    older traces and persisted call-result hydration are not misclassified.
    """
    cache_completeness: dict[str, str] = {}
    details: list[dict[str, str]] = []

    for event in events:
        if event.get("part_type") == "tool_response":
            output_data = event.get("output_data")
            if isinstance(output_data, dict):
                cache_id = output_data.get("cache_id")
                completeness = output_data.get("summary_completeness")
                if isinstance(cache_id, str) and isinstance(completeness, str):
                    cache_completeness[cache_id] = completeness
            continue

        if event.get("type") == "end":
            content = event.get("content")
            output_data = content.get("result") if isinstance(content, dict) else None
            if isinstance(output_data, dict):
                cache_id = output_data.get("cache_id")
                completeness = output_data.get("summary_completeness")
                if isinstance(cache_id, str) and isinstance(completeness, str):
                    cache_completeness[cache_id] = completeness
            continue

        tool_name = event.get("tool_name")
        input_data = event.get("input_data")
        if event.get("part_type") != "tool_request" and event.get("type") == "start":
            content = event.get("content")
            if isinstance(content, dict) and content.get("role") == "tool":
                tool_name = content.get("name")
                input_data = content.get("input")
        if tool_name != "get_cached_result":
            continue
        if isinstance(input_data, str):
            try:
                input_data = json.loads(input_data)
            except json.JSONDecodeError:
                input_data = None
        cache_id = input_data.get("cache_id") if isinstance(input_data, dict) else None
        completeness = cache_completeness.get(cache_id) if isinstance(cache_id, str) else None
        status = {"lossy": "justified", "complete": "needless"}.get(completeness, "unknown")
        detail = {"status": status}
        if isinstance(cache_id, str):
            detail["cache_id"] = cache_id
        details.append(detail)

    counts = {
        status: sum(detail["status"] == status for detail in details) for status in ("justified", "needless", "unknown")
    }
    return {"calls": len(details), **counts, "details": details}


def guardrail_blocked_run_context(run_context: dict | None) -> bool:
    """Return True when persisted run context shows a blocking guardrail verdict."""
    if not isinstance(run_context, dict):
        return False
    guardrails = run_context.get("guardrails")
    if not isinstance(guardrails, dict):
        return False

    evaluations = guardrails.get("evaluations")
    if isinstance(evaluations, dict):
        for evaluation in evaluations.values():
            if isinstance(evaluation, dict) and evaluation.get("status") in _GUARDRAIL_BLOCKED_STATUSES:
                return True

    evaluation = guardrails.get("evaluation")
    return isinstance(evaluation, dict) and evaluation.get("status") in _GUARDRAIL_BLOCKED_STATUSES


def response_effectively_empty(response: str | None) -> bool:
    """Return True when the agent produced no user-facing final text."""
    return not (response or "").strip()


def guardrail_block_should_auto_pass(*, response: str | None, run_context: dict | None) -> bool:
    """Auto-pass turns where guardrails blocked before any final response was delivered."""
    return guardrail_blocked_run_context(run_context) and response_effectively_empty(response)


def default_eval_artifact_dir() -> str:
    """Return the default directory for local eval artifacts."""
    return DEFAULT_EVAL_ARTIFACT_DIR


def default_eval_history_path() -> str:
    """Return the default local history path for eval summaries."""
    return str(Path(DEFAULT_EVAL_ARTIFACT_DIR) / "history.tsv")


def dashboard_api_base(api_base: str | None = None) -> str:
    """Return the evals dashboard API base URL from ``api_base`` or ``EVALS_DASHBOARD_URL``."""
    base = api_base or os.environ.get("EVALS_DASHBOARD_URL")
    if not base:
        raise RuntimeError("Set EVALS_DASHBOARD_URL (or pass the dashboard API base) to reach the evals dashboard.")
    return base.rstrip("/")


def build_dashboard_headers(*, content_type: bool = False) -> dict[str, str]:
    """Build dashboard request headers, including auth and Cloudflare Access credentials when configured."""
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = "application/json"

    evals_token = os.environ.get("EVALS_API_TOKEN")
    if evals_token:
        headers["Authorization"] = f"Bearer {evals_token}"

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
        or normalized.startswith(LOCAL_DATASET_NAMESPACE)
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


def _normalize_eval_dataset(payload: dict[str, Any]) -> EvalDataset:
    """Convert a dashboard scenario payload into the local EvalDataset model."""
    turns = []
    for raw_turn in payload.get("turns", []):
        turn_payload = dict(raw_turn)
        turn_payload["reference_tool_calls"] = _normalize_reference_call_list(
            turn_payload.get("reference_tool_calls"), "reference_tool_calls"
        )
        turn_payload["required_tool_calls"] = _normalize_reference_call_list(
            turn_payload.get("required_tool_calls"), "required_tool_calls"
        )
        turn_payload["forbidden_tool_calls"] = _normalize_reference_call_list(
            turn_payload.get("forbidden_tool_calls"), "forbidden_tool_calls"
        )
        turns.append(turn_payload)

    return EvalDataset(
        id=payload["id"],
        source_conversation_id=payload.get("source_conversation_id") or payload.get("dataset_id") or "unknown",
        agent=payload.get("agent", "MainAgent"),
        tags=[str(tag) for tag in payload.get("tags") or [] if str(tag).strip()],
        guardrails_enabled=bool(payload.get("guardrails_enabled", False)),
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


def _fetch_remote_scenarios_parallel(scenario_ids: list[str]) -> list[EvalDataset]:
    """Fetch remote scenarios concurrently, preserving input order on success."""
    max_workers = min(8, len(scenario_ids))
    results_by_id: dict[str, EvalDataset] = {}
    fetch_errors: list[tuple[str, BaseException]] = []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_id = {
            executor.submit(fetch_remote_scenario, scenario_id): scenario_id for scenario_id in scenario_ids
        }
        for future in as_completed(future_to_id):
            scenario_id = future_to_id[future]
            try:
                results_by_id[scenario_id] = future.result()
            except Exception as exc:  # noqa: BLE001 - collect per-scenario fetch failures
                fetch_errors.append((scenario_id, exc))

    if fetch_errors:
        failed_id, cause = fetch_errors[0]
        raise ValueError(f"Failed to fetch scenario '{failed_id}': {cause}") from cause

    return [results_by_id[scenario_id] for scenario_id in scenario_ids]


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

    if not scenario_ids_to_fetch:
        return []

    max_workers = min(8, len(scenario_ids_to_fetch))
    if max_workers <= 1:
        return [fetch_remote_scenario(scenario_id) for scenario_id in scenario_ids_to_fetch]

    return _fetch_remote_scenarios_parallel(scenario_ids_to_fetch)


def load_local_eval_scenarios(
    dataset_file: str,
    scenario_ids: list[str] | None = None,
) -> list[EvalDataset]:
    """Load and validate local scenarios, namespaced away from hosted datasets."""
    path = Path(dataset_file)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"Unable to read local eval dataset '{path}': {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Local eval dataset '{path}' contains invalid JSON: {exc}") from exc

    if not isinstance(payload, list):
        raise ValueError(f"Local eval dataset '{path}' must contain a JSON array of EvalDataset objects")

    try:
        datasets = [EvalDataset.model_validate(item) for item in payload]
    except ValidationError as exc:
        raise ValueError(f"Local eval dataset '{path}' does not match the EvalDataset schema: {exc}") from exc

    file_namespace = quote(path.stem, safe="-_") or "dataset"
    namespaced_datasets = [
        dataset.model_copy(
            update={
                "id": f"{LOCAL_DATASET_NAMESPACE}{file_namespace}/{quote(dataset.id, safe='-_')}",
                "source_conversation_id": f"{LOCAL_DATASET_NAMESPACE}{file_namespace}",
            }
        )
        for dataset in datasets
    ]
    if not scenario_ids:
        return namespaced_datasets

    namespaced_to_file_id = {
        namespaced.id: dataset.id for dataset, namespaced in zip(datasets, namespaced_datasets, strict=True)
    }
    file_scenario_ids = [namespaced_to_file_id.get(scenario_id, scenario_id) for scenario_id in scenario_ids]
    selected_file_ids = {dataset.id for dataset in filter_eval_scenarios(datasets, file_scenario_ids)}
    return [
        namespaced
        for dataset, namespaced in zip(datasets, namespaced_datasets, strict=True)
        if dataset.id in selected_file_ids
    ]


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


def parse_passed(value: str) -> bool:
    """Parse the scored-TSV `passed` column (the judge's binary verdict)."""
    return value.strip().lower() == "true"


# Columns every scored-results row must carry. The keep/discard verdict pivots on
# these, so the scored consumers (report/trajectory/upload) fail loud if any are
# missing rather than silently defaulting.
#
# `run_index` is required: run.py always emits it (a single `--repeat 1` run is
# run_index=0) and judge.py threads it into the scored TSV, so the current pipeline
# guarantees it on every path. It is load-bearing for the run-log lookup — judge,
# trajectory, and upload resolve each replay's response via run_log_key(eval_id,
# run_index) — so a missing column must fail loud with a clear message rather than
# raise a bare KeyError. report.py's Pass^k calc derives k from row multiplicity per
# (status, eval_id) rather than the run_index value, but still relies on the column
# being present. The codebase is pre-prod, so genuinely-old TSVs lacking it are not
# supported.
SCORED_REQUIRED_COLUMNS = (
    "eval_id",
    "run_index",
    "quality",
    "correctness",
    "completeness",
    "tool_selection",
    "formatting",
    "safety",
    "passed",
    "primary_failure",
)


def require_columns(rows: list[dict], required: tuple[str, ...], source: str = "Scored results") -> None:
    """Raise ValueError if any required column is absent from the parsed rows.

    `source` names the file kind in the error so callers reading non-scored TSVs
    (e.g. human calibration labels) point users at the right file.
    """
    if not rows:
        return
    missing = [column for column in required if column not in rows[0]]
    if missing:
        raise ValueError(f"{source} missing required column(s): {', '.join(missing)}")


def parse_logged_calls(log_entry: dict[str, str], key: str) -> list[str]:
    """Parse a comma-separated run-log call field into a list, dropping the 'none' sentinel."""
    raw = log_entry.get(key, "none")
    return [item.strip() for item in raw.split(",") if item.strip() and item.strip() != "none"]


def _coerce_mapping(value: Any) -> dict[str, Any]:
    """Return a dict from trace event content/metadata, including JSON strings."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _event_call_type(event: dict[str, Any]) -> str | None:
    metadata = _coerce_mapping(event.get("metadata"))
    call_type = metadata.get("call_type")
    if isinstance(call_type, str) and call_type.strip():
        return call_type.strip()
    call_type = event.get("call_type")
    return call_type.strip() if isinstance(call_type, str) and call_type.strip() else None


def _truncate_for_judge(text: str, *, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3] + "..."


def _extract_web_citations_from_value(value: object, seen_urls: set[str]) -> list[tuple[str, str]]:
    """Collect (title, url) pairs from nested search_web citation objects."""
    citations: list[tuple[str, str]] = []
    if isinstance(value, dict):
        citation = value.get("citation")
        if isinstance(citation, dict):
            url = citation.get("url")
            if isinstance(url, str) and url.strip():
                normalized_url = url.strip()
                if normalized_url not in seen_urls:
                    seen_urls.add(normalized_url)
                    title = citation.get("title") or citation.get("source_name") or ""
                    citations.append((str(title).strip(), normalized_url))
        for child in value.values():
            citations.extend(_extract_web_citations_from_value(child, seen_urls))
    elif isinstance(value, list):
        for item in value:
            citations.extend(_extract_web_citations_from_value(item, seen_urls))
    return citations


def _format_search_web_output_for_judge(result: object, *, max_chars: int) -> str:
    """Summarize search_web output with explicit source list for judge grounding."""
    citations = _extract_web_citations_from_value(result, set())
    parts: list[str] = []
    hit_lines: list[str] = []
    if isinstance(result, dict):
        results = result.get("results")
        sources = result.get("sources")
        if isinstance(sources, list):
            for source in sources[:8]:
                if not isinstance(source, dict) or not isinstance(source.get("citation"), dict):
                    continue
                citation = source["citation"]
                line = f"  - [{source.get('index')}] {citation.get('title') or '(untitled)'}: {citation.get('url')}"
                if source.get("date"):
                    line += f" (date: {source['date']})"
                if citation.get("description"):
                    line += f" — {_truncate_for_judge(str(citation['description']).strip(), max_chars=180)}"
                hit_lines.append(line)
            synthesis = result.get("synthesis")
            if isinstance(synthesis, str) and synthesis.strip():
                parts.append(
                    f"Synthesis preview: {_truncate_for_judge(synthesis.strip(), max_chars=max(200, max_chars // 3))}"
                )
        elif isinstance(results, list):
            for item in results[:8]:
                if not isinstance(item, dict):
                    continue
                citation = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                nested = citation.get("citation") if isinstance(citation, dict) else {}
                if not isinstance(nested, dict):
                    nested = {}
                title = item.get("title") or nested.get("title") or nested.get("source_name") or ""
                url = item.get("url") or nested.get("url") or ""
                date = item.get("date") or item.get("published_at") or nested.get("date") or ""
                snippet = item.get("snippet") or item.get("content") or nested.get("description") or ""
                if not any((title, url, date, snippet)):
                    continue
                line = f"  - {title or '(untitled)'}"
                if url:
                    line += f": {url}"
                if date:
                    line += f" (date: {date})"
                if snippet:
                    line += f" — {_truncate_for_judge(str(snippet).strip(), max_chars=180)}"
                hit_lines.append(line)
            first = results[0] if results else None
            if isinstance(first, dict):
                content = first.get("content")
                if isinstance(content, str) and content.strip() and not first.get("snippet"):
                    parts.append(
                        f"Synthesis preview: {_truncate_for_judge(content.strip(), max_chars=max(200, max_chars // 3))}"
                    )
    if hit_lines:
        parts.insert(0, "Hits:\n" + "\n".join(hit_lines))
    elif citations:
        source_lines = [f"  - {title}: {url}" if title else f"  - {url}" for title, url in citations]
        parts.insert(0, "Sources:\n" + "\n".join(source_lines))

    if parts:
        return _truncate_for_judge("\n".join(parts), max_chars=max_chars)

    return _serialize_tool_output(result, max_chars=max_chars)


def _serialize_tool_output(value: object, *, max_chars: int) -> str:
    """Serialize tool evidence for the judge: secrets redacted, then bounded to ``max_chars``."""
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, (dict, list)):
            return _truncate_for_judge(redact_text(value.strip(), max_chars=max_chars), max_chars=max_chars)
        value = parsed
    # Every item and string that could fit in ``max_chars`` survives redaction; the
    # serialized text is then cut to the same bound.
    safe_value = redact_value(value, max_depth=MAX_RESULT_DEPTH, max_items=max_chars, max_string=max_chars)
    if isinstance(safe_value, str):
        return _truncate_for_judge(safe_value.strip(), max_chars=max_chars)
    try:
        text = json.dumps(safe_value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = redact_text(str(safe_value).strip(), max_chars=max_chars)
    return _truncate_for_judge(text, max_chars=max_chars)


_JUDGE_TOOL_INPUT_KEYS = (
    "query",
    "account_id",
    "account_ids",
    "contact_id",
    "email_id",
    "thread_id",
    "meeting_uuid",
    "meeting_uuids",
    "record_id",
    "object_type",
    "name",
    "sender_email",
    "recipient_email",
    "days",
)


def _tool_input_from_start_content(content: dict[str, Any]) -> object:
    raw = content.get("input")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw.strip()
        return parsed
    return raw


def _format_tool_input_for_judge(value: object, *, max_chars: int = 400) -> str:
    if value in (None, "", [], {}):
        return ""
    if isinstance(value, dict):
        compact = {
            key: value[key] for key in _JUDGE_TOOL_INPUT_KEYS if key in value and value[key] not in (None, "", [], {})
        }
        return _serialize_tool_output(compact or value, max_chars=max_chars)
    return _truncate_for_judge(str(value).strip(), max_chars=max_chars)


def format_tool_log_for_judge(
    actual_tool_log: list[str],
    trace_entry: dict[str, Any] | None = None,
    *,
    max_output_chars: int = 4000,
) -> str:
    """Format executed tools plus trace outputs and tool errors for the LLM judge, secrets redacted."""
    outputs: list[tuple[str, str]] = []
    if isinstance(trace_entry, dict):
        events = trace_entry.get("events")
        if isinstance(events, list):
            call_id_to_name: dict[str, str] = {}
            call_id_to_args: dict[str, str] = {}
            for event in events:
                if not isinstance(event, dict) or event.get("type") != "start":
                    continue
                if _event_call_type(event) != "tool":
                    continue
                call_id = event.get("call_id")
                content = _coerce_mapping(event.get("content"))
                raw_name = content.get("name")
                name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
                if isinstance(call_id, str) and name:
                    call_id_to_name[call_id] = name
                    args = _format_tool_input_for_judge(_tool_input_from_start_content(content))
                    if args:
                        call_id_to_args[call_id] = args

            for event in events:
                if not isinstance(event, dict) or event.get("type") not in {"end", "error"}:
                    continue
                if _event_call_type(event) != "tool":
                    continue
                content = _coerce_mapping(event.get("content"))
                if not content:
                    continue
                call_id = event.get("call_id")
                name = call_id_to_name.get(call_id) if isinstance(call_id, str) else None
                if not name:
                    raw_name = content.get("name")
                    if isinstance(raw_name, str) and raw_name.strip():
                        name = raw_name.strip()
                if not name:
                    continue
                result = content.get("result")
                if result is None:
                    result = {key: value for key, value in content.items() if key not in {"name", "role"}}
                    if not result:
                        continue
                if name == "search_web":
                    serialized = _format_search_web_output_for_judge(result, max_chars=max_output_chars)
                else:
                    serialized = _serialize_tool_output(result, max_chars=max_output_chars)
                args = call_id_to_args.get(call_id) if isinstance(call_id, str) else ""
                if args:
                    serialized = f"args={args} → {serialized}" if serialized else f"args={args}"
                if serialized:
                    outputs.append((name, serialized))

    if not outputs:
        return ", ".join(actual_tool_log) if actual_tool_log else "(no tools executed)"

    lines = [f"- {name}: {output}" for name, output in outputs]
    output_names = {name for name, _ in outputs}
    extras = [name for name in actual_tool_log if name not in output_names]
    if extras:
        lines.append(f"- (names only, no output captured): {', '.join(extras)}")
    return "\n".join(lines)


def compute_tool_f1(expected: list[str], actual: list[str]) -> float | None:
    """Set-based F1 between reference and replayed tool trajectories.

    Returns ``None`` when both sides are empty so no-tool scenarios are not
    scored as a perfect tool-path match.
    """
    expected_set = {item.strip() for item in expected if item and item.strip()}
    actual_set = {item.strip() for item in actual if item and item.strip()}
    if not expected_set and not actual_set:
        return None
    if not expected_set or not actual_set:
        return 0.0
    true_positive = len(expected_set & actual_set)
    precision = true_positive / len(actual_set)
    recall = true_positive / len(expected_set)
    denominator = precision + recall
    if denominator == 0:
        return 0.0
    return 2 * precision * recall / denominator


def format_tool_f1(value: float | None) -> str:
    """Format tool F1 for scored TSV output; empty means not applicable."""
    return "" if value is None else f"{value:.3f}"


def parse_tool_f1(value: str | None) -> float | None:
    """Parse tool F1 from scored TSV; blank values mean not applicable."""
    if value is None or not str(value).strip():
        return None
    return float(value)


def build_turn_lookup(datasets: list[EvalDataset]) -> dict[str, dict]:
    """Build a lookup from `<dataset_id>_t<turn_index>` to reference data for that turn."""
    lookup: dict[str, dict] = {}
    for dataset in datasets:
        for turn_index, turn in enumerate(dataset.turns):
            lookup[f"{dataset.id}_t{turn_index}"] = {
                "user_message": turn.user_message,
                "reference_response": turn.reference_response,
                "reference_tool_calls": turn.reference_tool_calls,
                "required_tool_calls": turn.required_tool_calls,
                "forbidden_tool_calls": turn.forbidden_tool_calls,
            }
    return lookup


def resolve_reference_for_eval_id(eval_id: str, turn_lookup: dict[str, dict]) -> dict:
    """Resolve reference data for an eval id that may carry an all-agent replay suffix.

    Results rows namespace scenario ids like ``<dataset_id>__root_<agent_slug>_t0``
    while dataset references are keyed as ``<dataset_id>_t0``.
    """
    if eval_id in turn_lookup:
        return turn_lookup[eval_id]

    _scenario, turn_idx = split_eval_turn_suffix(eval_id)
    if turn_idx is None:
        turn_idx = 0
    dash_id = dashboard_scenario_id(eval_id)
    base_id = base_eval_scenario_id(eval_id)
    for key in (f"{dash_id}_t{turn_idx}", f"{base_id}_t{turn_idx}"):
        if key in turn_lookup:
            return turn_lookup[key]
    return {}


def parse_scored_tsv(path: str) -> list[dict]:
    """Parse a scored TSV file into a list of row dicts.

    Stays generic: it is also used to read the unscored run results.tsv. Only the
    trailing newline is stripped (not trailing tabs) so a row whose final column is
    empty keeps its full field count and is not silently dropped.
    """
    rows = []
    with open(path, encoding="utf-8") as f:
        header = f.readline().strip().split("\t")
        for line in f:
            values = line.rstrip("\n").split("\t")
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
        # Writer ends each block with a footer line of exactly `---`. Do not treat
        # markdown horizontal rules inside `response` as that footer — those are
        # agent text (e.g. section breaks in a triage writeup).
        lines = body.split("\n")
        while lines and lines[-1] == "":
            lines.pop()
        if lines and lines[-1] == "---":
            lines.pop()
        for line in lines:
            if line.startswith("---") and current_key != "response":
                current_key = None
                continue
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


def resolve_actual_response(
    log_entry: dict | None,
    trace_entry: dict | None,
) -> str:
    """Return the complete agent response from the run log or trace sidecar.

    Prefer the longer `final_response` from traces.jsonl when the parsed run log
    is truncated (historically caused by markdown `---` lines in the answer).
    """
    logged = ""
    if isinstance(log_entry, dict):
        candidate = log_entry.get("response")
        if isinstance(candidate, str):
            logged = candidate
    traced = ""
    if isinstance(trace_entry, dict):
        candidate = trace_entry.get("final_response")
        if isinstance(candidate, str):
            traced = candidate
    if len(traced) > len(logged):
        return traced
    return logged
