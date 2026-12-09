"""Keep global k6 distributions and tenant outcomes separate in campaign reports."""

from collections.abc import Mapping
import json
import os
from pathlib import Path
from typing import Any

from benchmarks.load.campaign_config import LimitName


def measurements(summary: dict[str, Any], *, profile: str, tenant: str | None = None) -> dict[str, Any]:
    suffix = "" if tenant is None else f"{{tenant:{tenant}}}"

    def values(name: str) -> dict[str, Any]:
        return summary.get("metrics", {}).get(name + suffix, {}).get("values", {})

    failure_prefix = "campaign_failures{" + (f"tenant:{tenant}," if tenant is not None else "") + "reason:"
    failure_reasons = {
        key.removeprefix(failure_prefix).removesuffix("}"): int(metric.get("values", {}).get("count", 0))
        for key, metric in summary.get("metrics", {}).items()
        if key.startswith(failure_prefix) and metric.get("values", {}).get("count", 0) > 0
    }
    latency = values("campaign_latency_ms")
    outcome = values("campaign_completed")
    first = values("campaign_first_token_ms")
    timing_samples = int(values("campaign_first_token_samples").get("count", 0))
    return {
        "attempts": int(values("campaign_attempts").get("count", 0)),
        "completed": int(outcome.get("passes", 0)),
        "failed": int(outcome.get("fails", 0)),
        "completed_rate": outcome.get("rate"),
        "rejected": int(values("campaign_rejected").get("count", 0)),
        "p50_ms": latency.get("med"),
        "p95_ms": latency.get("p(95)"),
        "p99_ms": latency.get("p(99)"),
        "first_token_p95_ms": first.get("p(95)") if timing_samples else None,
        "first_token_samples": timing_samples,
        "preparation_p95_ms": values("campaign_prep_ms").get("p(95)"),
        "run_to_first_text_p95_ms": (
            values("campaign_run_to_first_text_ms").get("p(95)")
            if values("campaign_run_to_first_text_samples").get("count", 0)
            else None
        ),
        "failure_reasons": failure_reasons,
        "profile": profile,
    }


def assess(stage: dict, summary: dict, limits: Mapping[LimitName, float], exit_code: int) -> dict:
    """A failing tenant fails the stage even when its global average passes."""
    overall = measurements(summary, profile=stage["profile"])
    tenants = {name: measurements(summary, profile=stage["profile"], tenant=name) for name in stage["tenants"]}
    failed, missing = [], []
    if exit_code:
        failed.append(f"k6 exited {exit_code}")
    dropped = int(summary.get("metrics", {}).get("dropped_iterations", {}).get("values", {}).get("count", 0))
    attempts = overall["attempts"]
    if dropped / max(1, dropped + attempts) > 0.01:
        failed.append("Dropped iteration rate exceeds 1% (arrivals not started by the generator)")
    if dropped:
        missing.append(
            "The generator did not sustain every offered arrival; this stage cannot establish a service ceiling"
        )
    for name, data in {"overall": overall, **tenants}.items():
        if not data["attempts"] or data["completed_rate"] is None:
            missing.append(f"{name}: missing load measurements")
            continue
        if data["completed"] + data["failed"] != data["attempts"]:
            missing.append(f"{name}: not all attempted work has an outcome")
        if data["completed_rate"] < 0.99 or data["rejected"] / data["attempts"] > 0.01:
            failed.append(f"{name}: success/rejection limit exceeded")
        if data["p95_ms"] is None:
            missing.append(f"{name}: missing latency measurement")
        elif stage["profile"] in limits and data["p95_ms"] > limits[stage["profile"]]:
            failed.append(f"{name}: p95 exceeds {limits[stage['profile']]} ms")
        if stage["profile"] == "chat" and "chat_first_token" in limits:
            if data["first_token_samples"] != data["completed"] or data["first_token_p95_ms"] is None:
                missing.append(f"{name}: first-text timing missing for successful turns")
            elif data["first_token_p95_ms"] > limits["chat_first_token"]:
                failed.append(f"{name}: first-text p95 exceeds {limits['chat_first_token']} ms")
    coverage = {}
    operations = ("conversations", "conversation", "timeline") if stage["profile"] == "read_path" else ("chat.turn",)
    for tenant in stage["tenants"]:
        coverage[tenant] = {
            operation: int(
                summary.get("metrics", {})
                .get(f"http_reqs{{tenant:{tenant},name:{operation}}}", {})
                .get("values", {})
                .get("count", 0)
            )
            for operation in operations
        }
        for operation, count in coverage[tenant].items():
            if not count:
                missing.append(f"{tenant}: {operation} was not measured under load")
    if stage["profile"] not in limits:
        missing.append("No configured p95 limit; reliability is measured, performance is not certified")
    return {
        "overall": overall,
        "tenants": tenants,
        "dropped_iterations": dropped,
        "achieved_per_second": attempts / stage["duration_seconds"],
        "verdict": "Fail" if failed else "Inconclusive" if missing else "Pass",
        "violations": failed,
        "limitations": missing,
        "operation_requests": coverage,
    }


def save_report(directory: Path, result: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)

    def write(path: Path, contents: str) -> None:
        partial = path.with_suffix(path.suffix + ".partial")
        with partial.open("w") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        partial.replace(path)

    write(directory / "campaign.json", json.dumps(result, indent=2) + "\n")
    lines = [
        "# Tenant load campaign",
        "",
        f"Run: `{result['run_id']}` · environment: `{result['environment']}` · {result['status']}",
        "",
        f"Target: {result['base_url']} · deployed commit: `{result['deployed_commit']}`",
        f"Image: `{result['image_digest']}` · harness: `{result['harness_commit']}`",
        f"Inference: {result['inference']} · model: `{result['model']}`",
        f"Harness has uncommitted changes: {result['harness_dirty']}. Target revision/image are operator-supplied.",
        "",
        "| Comparison / profile | Tenants | Offered / achieved per second | "
        "Completed / failed / rejected / dropped | p50 / p95 / p99 ms | Outcome |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for stage in result["stages"]:
        data = stage["overall"]
        latencies = " / ".join(
            "—" if data[key] is None else f"{data[key]:.1f}" for key in ("p50_ms", "p95_ms", "p99_ms")
        )
        lines.append(
            f"| {stage['comparison']} / {stage['profile']} | {len(stage['tenants'])} | "
            f"{stage['rate']} / {stage['achieved_per_second']:.2f} | "
            f"{data['completed']} / {data['failed']} / {data['rejected']} / {stage['dropped_iterations']} | "
            f"{latencies} | {stage['verdict']} |"
        )
    for comparison, profile in sorted({(stage["comparison"], stage["profile"]) for stage in result["planned_stages"]}):
        passing = [
            stage["rate"]
            for stage in result["stages"]
            if stage["comparison"] == comparison and stage["profile"] == profile and stage["verdict"] == "Pass"
        ]
        level = f"{max(passing)}/s" if passing else "none established"
        lines += ["", f"Highest tested passing level for {comparison} / {profile}: {level}."]
    for stage in result["stages"]:
        lines += ["", f"## {stage['id']}: {stage['comparison']} / {stage['profile']}", ""]
        lines += [f"Window: {stage['started_at']} – {stage['finished_at']} · summary: `{stage['summary_file']}`", ""]
        for name, data in stage["tenants"].items():
            lines.append(
                f"- `{name}`: {stage['users'][name]} authenticated identities; {data['attempts']} attempts, "
                f"{data['completed']} completed, {data['failed']} failed; p95 {data['p95_ms']} ms; "
                f"server-event first-text p95 {data['first_token_p95_ms']} ms."
            )
        measured = [
            (name, values["p95_ms"]) for name, values in stage["tenants"].items() if values["p95_ms"] is not None
        ]
        if measured:
            name, duration = max(measured, key=lambda item: item[1])
            lines.append(f"- Slowest tenant by p95: `{name}` ({duration:.1f} ms).")
        lines += [f"- {reason}" for reason in stage["violations"] + stage["limitations"]]
        lines.append(f"- Measured requests by tenant/operation: `{json.dumps(stage['operation_requests'])}`.")
        lines.append(
            f"- Failure classifications: `{json.dumps(stage['overall'].get('failure_reasons', {}))}`. "
            f"Safe correlated samples: `{stage['id']}.k6.log` (at most 3 per VU)."
        )
        lines.append(
            f"- Generator: {stage.get('max_vus', 'unknown')} configured VUs; "
            f"{stage['dropped_iterations']} arrivals never started."
        )
        lines.append(
            f"- Chat server-event timing p95: preparation {stage['overall']['preparation_p95_ms']} ms; "
            f"run start to first text {stage['overall'].get('run_to_first_text_p95_ms')} ms."
        )
        lines.append(f"- Stage-owned conversations removed: {stage['cleanup']['remaining'] == 0}.")
    lines += [
        "",
        "## Limits and cleanup",
        "",
        f"Stop reason: {result.get('stop_reason') or 'matrix completed'}.",
        f"Cleanup: {json.dumps(result.get('cleanup', {}))}",
        f"Stages not completed: {len(result['planned_stages']) - len(result['stages'])}.",
        "",
        "Short core API/chat workloads only; no browser, tool-journey, security, or autoscaling certification.",
        "First text uses server timestamps, not browser arrival. HTTP latency is measured by the generator.",
        "Run start to first text includes agent/provider work; it is not an isolated provider latency measurement.",
        "Failure classifications do not establish root cause; correlate sampled request IDs with server logs.",
        "Tenant percentiles are not averaged. Stages have separate distributions; sparse p99 is limited evidence.",
        "Dropped iterations are global generator scheduling failures; they are not assigned to individual tenants.",
        "Cost is not measured. Real inference consumes provider budget, including preparation and warmup.",
        "The highest passing stage is a tested level, not a service ceiling. "
        "See campaign.json for configuration, dataset and telemetry.",
    ]
    write(directory / "report.md", "\n".join(lines) + "\n")
