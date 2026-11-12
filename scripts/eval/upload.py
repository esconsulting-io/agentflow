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
from collections import Counter
from dataclasses import dataclass
import gzip
import json
import os
import sys
import time
from urllib.parse import quote
import uuid

from dotenv import load_dotenv
import httpx

from framework.security.redaction import redact_value
from scripts.eval.provider_unavailable import normalize_verdict
from scripts.eval.utils import (
    SCORED_REQUIRED_COLUMNS,
    build_dashboard_headers,
    dashboard_api_base,
    dashboard_scenario_id,
    disambiguated_dashboard_scenario_id,
    normalize_dataset_id,
    parse_logged_calls,
    parse_passed,
    parse_run_log,
    parse_scored_tsv,
    parse_tool_f1,
    require_columns,
    run_log_key,
    split_eval_turn_suffix,
)

load_dotenv(override=True)

# Keep in lockstep with the eval dashboard's trace-body validation.
# Wire size is the gzipped (or identity) HTTP body; JSON size is post-decompress.
MAX_TRACE_BODY_BYTES = 10 * 1024 * 1024
MAX_TRACE_JSON_BYTES = 25 * 1024 * 1024
TRACE_UPLOAD_ATTEMPTS = 3
_TRACE_TRUNCATION_MAX_STRING_FLOOR = 256
_TRACE_TRUNCATION_MAX_STRING_CEILING = 200_000
_STREAMING_EVENT_TYPES = frozenset({"delta"})


@dataclass(frozen=True)
class TraceUploadFailure:
    identity: str
    reason: str


class TraceUploadBatchError(RuntimeError):
    def __init__(self, run_id: str, failures: list[TraceUploadFailure]) -> None:
        self.run_id = run_id
        self.failures = tuple(failures)
        details = "; ".join(f"{failure.identity}: {failure.reason}" for failure in failures)
        super().__init__(f"Run {run_id} has failed trace uploads: {details}")


def _eval_id_scenario_and_turn(eval_id: str) -> tuple[str, int]:
    """Return the dashboard scenario id and turn index for a scored eval id."""
    _scenario, turn_index = split_eval_turn_suffix(eval_id)
    return dashboard_scenario_id(eval_id), turn_index if turn_index is not None else 0


def _non_negative_int(*values: object) -> int:
    """Return the first parseable non-negative integer, else 0."""
    for value in values:
        if value is None or value == "":
            continue
        try:
            parsed = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        return parsed if parsed > 0 else 0
    return 0


def _trace_metrics(trace: dict | None) -> dict:
    if not isinstance(trace, dict):
        return {}
    metrics = trace.get("metrics")
    return metrics if isinstance(metrics, dict) else {}


def _cache_tokens_from_trace(trace: dict) -> tuple[int, int]:
    """Sum cache read/write tokens from all trace event payloads."""
    cached = 0
    cache_write = 0
    events = trace.get("events")
    if not isinstance(events, list):
        return cached, cache_write
    for event in events:
        if not isinstance(event, dict):
            continue
        content = event.get("content")
        if not isinstance(content, dict):
            continue
        for key, target in (
            ("cached_tokens", "cached"),
            ("primary_cache_read_tokens", "cached"),
            ("cache_read_tokens", "cached"),
            ("cache_write_tokens", "cache_write"),
            ("primary_cache_creation_tokens", "cache_write"),
            ("cache_creation_tokens", "cache_write"),
        ):
            raw = content.get(key)
            if isinstance(raw, (int, float)) and raw > 0:
                if target == "cached":
                    cached += int(raw)
                else:
                    cache_write += int(raw)
    return cached, cache_write


def _extract_run_metadata(
    run_log: str | None,
    traces: list[dict] | None,
) -> tuple[str, int, int]:
    """Derive run-level model and cache token totals from logs and traces."""
    models: list[str] = []
    cached_total = 0
    cache_write_total = 0

    if run_log:
        log_entries = parse_run_log(run_log)
        for entry in log_entries.values():
            model = entry.get("model")
            if isinstance(model, str) and model.strip():
                models.append(model.strip())

    for trace in traces or []:
        if not isinstance(trace, dict):
            continue
        model = trace.get("model")
        if isinstance(model, str) and model.strip():
            models.append(model.strip())
        cached, cache_write = _cache_tokens_from_trace(trace)
        cached_total += cached
        cache_write_total += cache_write

    if not models:
        return "", cached_total, cache_write_total
    return Counter(models).most_common(1)[0][0], cached_total, cache_write_total


def _trace_lookup(traces: list[dict] | None) -> dict[tuple[str, int, int], dict]:
    """Index traces by dashboard (scenario_id, turn_index, run_index)."""
    lookup: dict[tuple[str, int, int], dict] = {}
    for trace in traces or []:
        if not isinstance(trace, dict):
            continue
        try:
            scenario_id, turn_index, run_index = _trace_upload_identity(trace)
        except ValueError:
            continue
        lookup[(scenario_id, turn_index, run_index)] = trace
        try:
            rooted_id, _, _ = _trace_upload_identity(trace, preserve_root=True)
        except ValueError:
            continue
        if rooted_id != scenario_id:
            lookup.setdefault((rooted_id, turn_index, run_index), trace)
    return lookup


def _snapshot_from_trace(trace: dict | None) -> tuple[str, str, str]:
    """Return (user_message, expected_response, expected_tool_calls_json) from a trace."""
    if not trace:
        return "", "", "[]"
    user_message = trace.get("user_input") or trace.get("user_message") or ""
    if not isinstance(user_message, str):
        user_message = ""
    expected_response = trace.get("reference_response") or trace.get("expected_response") or ""
    if not isinstance(expected_response, str):
        expected_response = ""
    tool_calls = trace.get("reference_tool_calls") or trace.get("expected_tool_calls") or []
    if isinstance(tool_calls, str):
        tool_calls_json = tool_calls if tool_calls.strip() else "[]"
    else:
        tool_calls_json = json.dumps(tool_calls if isinstance(tool_calls, list) else [])
    return user_message, expected_response, tool_calls_json


def build_run_payload(
    scored_tsv: str,
    run_log: str | None,
    dataset_id: str,
    tag: str,
    commit_sha: str,
    traces: list[dict] | None = None,
    judge_model: str = "",
    replay_id: str = "",
) -> dict:
    """Build the JSON payload for POST /api/runs."""
    rows = parse_scored_tsv(scored_tsv)
    require_columns(rows, SCORED_REQUIRED_COLUMNS)
    log_entries = parse_run_log(run_log) if run_log else {}
    trace_by_identity = _trace_lookup(traces)
    score_identity_counts = Counter(
        (
            dashboard_scenario_id(row["eval_id"]),
            _eval_id_scenario_and_turn(row["eval_id"])[1],
            int(row["run_index"]),
        )
        for row in rows
    )

    scores = []
    for row in rows:
        eval_id = row["eval_id"]
        scenario_id, turn_index = _eval_id_scenario_and_turn(eval_id)
        identity = (scenario_id, turn_index, int(row["run_index"]))
        if score_identity_counts[identity] > 1:
            scenario_id = disambiguated_dashboard_scenario_id(eval_id)

        log_entry = log_entries.get(run_log_key(eval_id, int(row["run_index"])), {})
        trace = trace_by_identity.get((scenario_id, turn_index, int(row["run_index"])))
        user_message, expected_response, expected_tool_calls = _snapshot_from_trace(trace)

        scores.append(
            {
                "scenario_id": scenario_id,
                "turn_index": turn_index,
                "run_index": int(row["run_index"]),
                "quality": float(row["quality"]),
                "correctness": float(row["correctness"]),
                "completeness": float(row["completeness"]),
                "tool_selection": float(row["tool_selection"]),
                "tool_f1": parse_tool_f1(row.get("tool_f1")),
                "formatting": float(row["formatting"]),
                "safety": float(row["safety"]),
                "passed": parse_passed(row["passed"]),
                "primary_failure": row["primary_failure"],
                "verdict": normalize_verdict(
                    passed=parse_passed(row["passed"]),
                    primary_failure=row["primary_failure"],
                    verdict=row.get("verdict"),
                ),
                "latency_ms": float(row.get("latency_ms", 0)),
                "cost_usd": float(row.get("cost_usd", 0)),
                "tokens_in": _non_negative_int(
                    log_entry.get("tokens_in"),
                    _trace_metrics(trace).get("tokens_in"),
                ),
                "tokens_out": _non_negative_int(
                    log_entry.get("tokens_out"),
                    _trace_metrics(trace).get("tokens_out"),
                ),
                "actual_tool_calls": json.dumps(parse_logged_calls(log_entry, "tools_called")),
                "actual_direct_tool_calls": json.dumps(parse_logged_calls(log_entry, "direct_tool_calls")),
                "actual_sub_agent_calls": json.dumps(parse_logged_calls(log_entry, "sub_agent_calls")),
                "actual_task_calls": json.dumps(parse_logged_calls(log_entry, "task_calls")),
                "actual_response": log_entry.get("response", "")[:5000],
                "user_message": user_message[:5000],
                "expected_response": expected_response[:5000],
                "expected_tool_calls": expected_tool_calls,
                "critique": row.get("critique", "")[:2000],
                "error": log_entry.get("error", ""),
            }
        )

    model, cached_tokens, cache_write_tokens = _extract_run_metadata(run_log, traces)

    return {
        "id": f"run_{uuid.uuid4().hex[:12]}",
        "dataset_id": dataset_id,
        "tag": tag,
        "commit_sha": commit_sha,
        "status": "running",
        "model": model,
        "judge_model": judge_model,
        "replay_id": replay_id,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "scores": scores,
    }


def load_trace_jsonl(path: str) -> list[dict]:
    """Load complete turn traces from a JSONL sidecar."""
    traces: list[dict] = []
    with open(path, encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                trace = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid trace JSONL at {path}:{line_number}: {exc.msg}") from exc
            if not isinstance(trace, dict):
                raise ValueError(f"Invalid trace JSONL at {path}:{line_number}: expected an object")
            traces.append(trace)
    return traces


def _trace_sidecar_for_run_log(run_log: str) -> str:
    root, _extension = os.path.splitext(run_log)
    return f"{root}.traces.jsonl"


def _discover_run_log_and_trace(
    scored_tsv: str,
    run_log: str | None,
    trace_jsonl: str | None,
) -> tuple[str | None, str | None]:
    """Resolve sibling artifacts independently from the scored TSV path."""
    scored_dir, scored_name = os.path.split(scored_tsv)
    results_name = scored_name.replace("scored_", "results_", 1)
    if results_name == scored_name and scored_name.startswith("scored."):
        results_name = scored_name.replace("scored.", "results.", 1)
    results_root, _extension = os.path.splitext(os.path.join(scored_dir, results_name))
    run_log_candidate = f"{results_root}.log"
    if not os.path.exists(run_log_candidate):
        sibling_results = os.path.join(scored_dir, "results.tsv")
        if os.path.exists(sibling_results):
            sibling_root, _extension = os.path.splitext(sibling_results)
            run_log_candidate = f"{sibling_root}.log"

    resolved_run_log = run_log
    if not resolved_run_log and os.path.exists(run_log_candidate):
        resolved_run_log = run_log_candidate

    resolved_trace = trace_jsonl
    if not resolved_trace:
        trace_candidate = _trace_sidecar_for_run_log(resolved_run_log or run_log_candidate)
        if os.path.exists(trace_candidate):
            resolved_trace = trace_candidate

    return resolved_run_log, resolved_trace


def _encode_trace_json(trace: dict) -> bytes:
    return json.dumps(trace, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _redact_trace(trace: dict, *, max_string: int = sys.maxsize) -> dict:
    redacted = redact_value(
        trace,
        max_depth=100,
        max_items=1_000_000,
        max_string=max_string,
    )
    if not isinstance(redacted, dict):
        raise ValueError("Trace redaction did not produce a JSON object")
    return redacted


def _redact_full_trace(trace: dict) -> dict:
    """Redact a trace without applying the diagnostic helper's truncation bounds."""
    return _redact_trace(trace)


def _maybe_gzip_trace_body(body: bytes, *, max_bytes: int) -> tuple[bytes, dict[str, str]]:
    if len(body) <= max_bytes:
        return body, {}
    compressed = gzip.compress(body, compresslevel=6)
    if len(compressed) <= max_bytes:
        return compressed, {"Content-Encoding": "gzip"}
    return body, {}


def _trace_upload_body(trace: dict, *, max_bytes: int) -> tuple[bytes, dict[str, str]]:
    body = _encode_trace_json(trace)
    return _maybe_gzip_trace_body(body, max_bytes=max_bytes)


def _trace_truncation_marker(
    *,
    scenario_id: str,
    turn_index: int,
    run_index: int,
    original_byte_size: int,
    max_bytes: int,
) -> dict:
    return {
        "scenario_id": scenario_id,
        "turn_index": turn_index,
        "run_index": run_index,
        "status": "truncated",
        "trace_omitted": {
            "reason": "size_limit",
            "original_byte_size": original_byte_size,
            "max_byte_size": max_bytes,
        },
        "events": [],
    }


def _compact_trace_for_upload(trace: dict) -> dict:
    """Drop streaming token deltas so an oversized trace can still be uploaded.

    Start/end/error events and top-level fields (including ``final_response``)
    are kept. The dashboard timeline reconstructs tool I/O from those events.
    """
    events = trace.get("events")
    if not isinstance(events, list):
        return trace

    kept: list[object] = []
    dropped = 0
    for event in events:
        if isinstance(event, dict) and event.get("type") in _STREAMING_EVENT_TYPES:
            dropped += 1
            continue
        kept.append(event)
    if dropped == 0:
        return trace

    compacted = dict(trace)
    compacted["events"] = kept
    meta = dict(compacted["trace_compacted"]) if isinstance(compacted.get("trace_compacted"), dict) else {}
    meta["reason"] = "size_limit"
    meta["dropped_delta_events"] = dropped
    compacted["trace_compacted"] = meta
    return compacted


def _prepare_trace_for_upload(
    trace: dict,
    *,
    scenario_id: str,
    turn_index: int,
    run_index: int,
    max_bytes: int,
    max_json_bytes: int | None = None,
) -> tuple[dict, bytes, dict[str, str], dict | None]:
    """Fit a trace into the dashboard upload limit, preserving as much content as possible.

    The dashboard rejects gzipped uploads whose decompressed JSON exceeds
    ``MAX_TRACE_JSON_BYTES`` even when the compressed wire body is under
    ``MAX_TRACE_BODY_BYTES``. Highly compressible traces (large repeated tool
    payloads) must therefore be compacted/truncated against both limits.
    """
    json_limit = MAX_TRACE_JSON_BYTES if max_json_bytes is None else max_json_bytes
    full_redacted = _redact_trace(trace)
    original_byte_size = len(_encode_trace_json(full_redacted))

    def fits(candidate: dict) -> tuple[bytes, dict[str, str]] | None:
        json_body = _encode_trace_json(candidate)
        if len(json_body) > json_limit:
            return None
        body, headers = _maybe_gzip_trace_body(json_body, max_bytes=max_bytes)
        if len(body) <= max_bytes:
            return body, headers
        return None

    attempt = fits(full_redacted)
    if attempt is not None:
        return full_redacted, attempt[0], attempt[1], None

    compacted = _compact_trace_for_upload(full_redacted)
    if compacted is not full_redacted:
        compacted = dict(compacted)
        meta = dict(compacted.get("trace_compacted") or {})
        meta["original_byte_size"] = original_byte_size
        meta["max_byte_size"] = max_bytes
        compacted["trace_compacted"] = meta
        attempt = fits(compacted)
        if attempt is not None:
            return compacted, attempt[0], attempt[1], compacted["trace_compacted"]

    def with_truncation_meta(candidate: dict, max_string: int) -> dict:
        truncated_trace = dict(candidate)
        truncated_trace["trace_truncated"] = {
            "reason": "size_limit",
            "original_byte_size": original_byte_size,
            "max_byte_size": max_bytes,
            "max_string_chars": max_string,
        }
        return truncated_trace

    lo = _TRACE_TRUNCATION_MAX_STRING_FLOOR
    hi = _TRACE_TRUNCATION_MAX_STRING_CEILING
    best: tuple[dict, int] | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _redact_trace(trace, max_string=mid)
        candidate_with_meta = with_truncation_meta(candidate, mid)
        if fits(candidate_with_meta) is not None:
            best = (candidate_with_meta, mid)
            lo = mid + 1
        else:
            hi = mid - 1

    if best is not None:
        truncated_trace, max_string = best
        body, headers = _trace_upload_body(truncated_trace, max_bytes=max_bytes)
        truncation_meta = truncated_trace["trace_truncated"]
        return truncated_trace, body, headers, truncation_meta

    marker = _trace_truncation_marker(
        scenario_id=scenario_id,
        turn_index=turn_index,
        run_index=run_index,
        original_byte_size=original_byte_size,
        max_bytes=max_bytes,
    )
    body, headers = _trace_upload_body(marker, max_bytes=max_bytes)
    return marker, body, headers, marker["trace_omitted"]


def _trace_upload_identity(trace: dict, *, preserve_root: bool = False) -> tuple[str, int, int]:
    raw_scenario_id = trace.get("scenario_id") or trace.get("eval_id")
    if not isinstance(raw_scenario_id, str) or not raw_scenario_id:
        raise ValueError("Trace is missing scenario_id")
    if preserve_root:
        scenario_id = disambiguated_dashboard_scenario_id(raw_scenario_id)
    else:
        scenario_id = dashboard_scenario_id(raw_scenario_id)
    try:
        turn_index = int(trace.get("turn_index", 0))
        run_index = int(trace.get("run_index", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("Trace turn_index and run_index must be integers") from exc
    if turn_index < 0 or run_index < 0:
        raise ValueError("Trace turn_index and run_index must be non-negative")
    return scenario_id, turn_index, run_index


def _patch_run_status(base: str, run_id: str, status: str) -> bool:
    try:
        resp = httpx.patch(
            f"{base}/runs",
            params={"id": run_id},
            json={"status": status},
            headers=build_dashboard_headers(content_type=True),
            timeout=30.0,
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        print(f"  Failed to mark run {status}: {exc}", file=sys.stderr)
        return False
    if resp.status_code not in (200, 204):
        print(
            f"  Failed to mark run {status}: HTTP {resp.status_code} — {resp.text[:200]}",
            file=sys.stderr,
        )
        return False
    return True


def _upload_trace(
    base: str,
    run_id: str,
    trace: dict,
    *,
    preserve_root: bool = False,
) -> TraceUploadFailure | None:
    try:
        scenario_id, turn_index, run_index = _trace_upload_identity(trace, preserve_root=preserve_root)
        _, encoded, extra_headers, truncation_meta = _prepare_trace_for_upload(
            trace,
            scenario_id=scenario_id,
            turn_index=turn_index,
            run_index=run_index,
            max_bytes=MAX_TRACE_BODY_BYTES,
        )
    except (TypeError, ValueError) as exc:
        return TraceUploadFailure(identity="unknown trace", reason=str(exc))

    identity = f"{scenario_id} t{turn_index} r{run_index}"
    if truncation_meta is not None:
        original_byte_size = truncation_meta.get("original_byte_size", "?")
        print(
            f"  WARNING: trace {identity} reduced from {original_byte_size} bytes "
            f"to fit the {MAX_TRACE_BODY_BYTES} byte upload / "
            f"{MAX_TRACE_JSON_BYTES} byte JSON limit",
            file=sys.stderr,
        )

    trace_url = f"{base}/runs/{quote(run_id, safe='')}/traces/{quote(scenario_id, safe='')}/{turn_index}/{run_index}"
    headers = build_dashboard_headers(content_type=True)
    headers.update(extra_headers)
    for attempt in range(1, TRACE_UPLOAD_ATTEMPTS + 1):
        try:
            resp = httpx.put(
                trace_url,
                content=encoded,
                headers=headers,
                timeout=60.0,
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            if attempt < TRACE_UPLOAD_ATTEMPTS:
                time.sleep(0.5 * (2 ** (attempt - 1)))
                continue
            return TraceUploadFailure(identity=identity, reason=str(exc))
        if resp.status_code in (200, 201, 204):
            return None
        if (resp.status_code == 429 or resp.status_code >= 500) and attempt < TRACE_UPLOAD_ATTEMPTS:
            time.sleep(0.5 * (2 ** (attempt - 1)))
            continue
        return TraceUploadFailure(
            identity=identity,
            reason=f"HTTP {resp.status_code} — {resp.text[:200]}",
        )
    return TraceUploadFailure(identity=identity, reason="upload attempts exhausted")


def upload_run(
    payload: dict,
    api_base: str | None = None,
    traces: list[dict] | None = None,
) -> dict | None:
    """Create a dashboard run, upload its traces, and finalize its status.

    Payloads using the legacy ``status=completed`` contract retain the original
    POST-only behavior.
    """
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
        else:
            print(f"  Upload failed: HTTP {resp.status_code} — {resp.text[:200]}", file=sys.stderr)
            return None
    except httpx.ConnectError:
        print(f"  Upload skipped: dashboard unreachable at {base}", file=sys.stderr)
        return None
    except (httpx.HTTPError, OSError, ValueError) as exc:
        print(f"  Upload failed: {exc}", file=sys.stderr)
        return None

    response_run_id = data.get("id")
    if not isinstance(response_run_id, str) or not response_run_id:
        print("  Upload failed: dashboard response did not include a run id", file=sys.stderr)
        return None
    run_id = response_run_id

    if payload.get("status") != "running":
        return data

    trace_list = traces or []
    score_identities = {
        (
            score.get("scenario_id"),
            int(score.get("turn_index", 0)),
            int(score.get("run_index", 0)),
        )
        for score in payload.get("scores", [])
        if isinstance(score, dict) and isinstance(score.get("scenario_id"), str)
    }
    trace_identity_counts: Counter[tuple[str, int, int]] = Counter()
    for trace in trace_list:
        try:
            scenario_id, turn_index, run_index = _trace_upload_identity(trace)
        except ValueError:
            continue
        trace_identity_counts[(scenario_id, turn_index, run_index)] += 1

    failed_traces: list[TraceUploadFailure] = []
    for trace in trace_list:
        preserve_root = False
        identity_label = "unknown trace"
        try:
            scenario_id, turn_index, run_index = _trace_upload_identity(trace)
            rooted_scenario_id, _, _ = _trace_upload_identity(trace, preserve_root=True)
            preserve_root = (
                trace_identity_counts[(scenario_id, turn_index, run_index)] > 1
                or (rooted_scenario_id, turn_index, run_index) in score_identities
            )
            upload_scenario_id = rooted_scenario_id if preserve_root else scenario_id
            identity_label = f"{upload_scenario_id} t{turn_index} r{run_index}"
        except ValueError:
            pass
        failure = _upload_trace(base, run_id, trace, preserve_root=preserve_root)
        if failure is not None:
            if failure.identity == "unknown trace":
                failure = TraceUploadFailure(identity=identity_label, reason=failure.reason)
            failed_traces.append(failure)

    if failed_traces:
        # Scores are already stored. Keep the run completed so it still appears
        # on dataset charts; a missing trace should not hide the whole result.
        if not _patch_run_status(base, run_id, "completed"):
            raise TraceUploadBatchError(run_id, failed_traces)
        raise TraceUploadBatchError(run_id, failed_traces)

    if not _patch_run_status(base, run_id, "completed"):
        return None
    return data


def main():
    parser = argparse.ArgumentParser(description="Upload scored eval results to the evals dashboard")
    parser.add_argument("--scored", required=True, help="Path to scored TSV file")
    parser.add_argument("--run-log", default=None, help="Path to run log (for responses/tools)")
    parser.add_argument("--trace-jsonl", default=None, help="Path to structured trace JSONL sidecar")
    parser.add_argument("--dataset-id", required=True, help="Dataset ID in the dashboard")
    parser.add_argument("--tag", required=True, help="Run tag (e.g. baseline, iter_1)")
    parser.add_argument("--commit", default="", help="Git commit SHA")
    parser.add_argument("--api-base", default=None, help="Dashboard API base URL override")
    parser.add_argument(
        "--judge-model",
        default="",
        help="LLM judge model id stored on the dashboard run",
    )
    parser.add_argument(
        "--replay-id",
        default="",
        help="Shared id linking judge uploads of the same agent replay",
    )
    args = parser.parse_args()

    if not os.path.exists(args.scored):
        print(f"ERROR: scored TSV not found: {args.scored}", file=sys.stderr)
        sys.exit(1)

    try:
        dataset_id = normalize_dataset_id(args.dataset_id)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    run_log, trace_jsonl = _discover_run_log_and_trace(args.scored, args.run_log, args.trace_jsonl)
    if not trace_jsonl:
        print("WARNING: no trace sidecar found; uploading scores without dashboard traces", file=sys.stderr)

    try:
        traces = load_trace_jsonl(trace_jsonl) if trace_jsonl else []
    except (OSError, ValueError) as exc:
        print(
            f"ERROR: {exc}. Pass --trace-jsonl with a valid sidecar; "
            "upload aborted to avoid completing the run without its traces.",
            file=sys.stderr,
        )
        sys.exit(1)

    payload = build_run_payload(
        scored_tsv=args.scored,
        run_log=run_log,
        dataset_id=dataset_id,
        tag=args.tag,
        commit_sha=args.commit,
        traces=traces,
        judge_model=args.judge_model.strip(),
        replay_id=args.replay_id.strip(),
    )

    try:
        result = upload_run(payload, api_base=args.api_base, traces=traces)
    except TraceUploadBatchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()
