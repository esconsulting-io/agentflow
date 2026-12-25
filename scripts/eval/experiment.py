"""Run a durable product eval and compare its retained verdicts without another judge.

New executions use the authenticated product API and an explicit positive run cap.
Historical dashboard TSVs remain readable with ``scripts.eval.report``; dashboard
queue jobs use the same product execution and judge lifecycle.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from typing import Any
from urllib.parse import quote

import httpx

from agentflow_core.evals.regression import IncomparableRuns, ProductRunReceipt, compare_product_runs
from scripts.eval.product import ProductEvalClient, parse_object, read_product_receipt


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Historical TSV reports: python -m scripts.eval.report --results scored.tsv "
            "--compare BASELINE_TAG CANDIDATE_TAG"
        ),
    )
    parser.add_argument("--base-url", default=os.environ.get("AGENTFLOW_URL"), required=False)
    parser.add_argument("--baseline", type=Path, required=True, help="Retained product snapshot, not a dashboard TSV")
    parser.add_argument("--baseline-position", type=int, default=0)
    parser.add_argument("--candidate-position", type=int, default=0)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--request-file", type=Path, help="Normal product run request with an explicit max_cost_usd")
    selection.add_argument("--candidate-run-id", help="Read an existing product run; never starts paid work")
    parser.add_argument("--idempotency-key")
    parser.add_argument("--confirm-model-calls", action="store_true")
    parser.add_argument(
        "--output", type=Path, required=True, help="JSON comparison report and sibling recovery receipts"
    )
    parser.add_argument("--poll-seconds", type=float, default=2)
    parser.add_argument("--timeout-seconds", type=float, default=1800)
    args = parser.parse_args(argv)
    outputs = {
        path.resolve()
        for path in (
            args.output,
            args.output.with_suffix(".operation.json"),
            args.output.with_suffix(".candidate.json"),
        )
    }
    if args.baseline.resolve() in outputs or (args.request_file is not None and args.request_file.resolve() in outputs):
        parser.error("Output and recovery receipts must not replace the baseline or request file")
    if not args.base_url:
        parser.error("--base-url or AGENTFLOW_URL is required")
    if args.baseline_position < 0 or args.candidate_position < 0:
        parser.error("Candidate positions must be nonnegative")
    if not 0 < args.poll_seconds <= 60 or not 0 < args.timeout_seconds <= 86400:
        parser.error("Use a positive poll interval up to60 seconds and timeout up to86400 seconds")
    if args.request_file and (
        not args.confirm_model_calls
        or not args.idempotency_key
        or args.idempotency_key != args.idempotency_key.strip()
        or len(args.idempotency_key) > 128
    ):
        parser.error(
            "Starting requires --confirm-model-calls and an exact nonempty idempotency key up to128 characters"
        )
    if args.candidate_run_id and (args.candidate_run_id != args.candidate_run_id.strip() or not args.candidate_run_id):
        parser.error("Use the exact candidate run ID")
    return args


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(value, sort_keys=True, indent=2) + "\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def run(
    args: argparse.Namespace,
    *,
    client: ProductEvalClient,
    comparison=compare_product_runs,
    expected_baseline_sha256: str | None = None,
    expected_request_sha256: str | None = None,
) -> tuple[dict[str, Any], int]:
    baseline, baseline_hash = read_product_receipt(args.baseline)
    if expected_baseline_sha256 is not None and baseline_hash != expected_baseline_sha256:
        raise IncomparableRuns("Reviewed baseline changed before product admission")
    # Validate the reviewed baseline before starting anything. A completed but unversioned historical run cannot gate.
    from agentflow_core.evals.regression import product_scoring_receipt

    product_scoring_receipt(baseline, candidate_position=args.baseline_position, require_request_settings=True)
    operation_path = args.output.with_suffix(".operation.json")
    candidate_path = args.output.with_suffix(".candidate.json")
    run_id = args.candidate_run_id
    if args.request_file:
        request_raw = args.request_file.read_bytes()
        request_hash = hashlib.sha256(request_raw).hexdigest()
        if expected_request_sha256 is not None and request_hash != expected_request_sha256:
            raise IncomparableRuns("Reviewed request changed before product admission")
        body = parse_object(request_raw)
        # The server owns exact validation and budget admission; preflight refuses an invalid or unavailable cap.
        if body.get("max_cost_usd") is None:
            raise ValueError("An explicit positive max_cost_usd is required")
        binding = {
            "schema_version": 1,
            "api_origin": args.base_url,
            "request_sha256": request_hash,
            "idempotency_key": args.idempotency_key,
            "baseline_receipt_sha256": baseline_hash,
            "baseline_position": args.baseline_position,
            "candidate_position": args.candidate_position,
        }
        retained = operation_path.exists()
        if retained:
            accepted = parse_object(operation_path.read_bytes())
            if accepted.get("binding") != binding:
                raise ValueError("This output belongs to another reviewed request or baseline")
            run_id = accepted.get("run_id")
            if run_id is not None and (not isinstance(run_id, str) or not run_id or run_id != run_id.strip()):
                raise ValueError("The retained operation has an invalid run ID")
        if run_id is None:
            if not retained:
                preflight = client.request("POST", "runs/preflight", body=body)
                if preflight.get("budget_status") != "available" or preflight.get("max_cost_usd") is None:
                    raise ValueError("The product API did not confirm available capped execution")
                _write(operation_path, {"binding": binding, "run_id": None})
            # A lost acceptance retries the exact authorized request; a fresh preflight must not hide its saved run.
            accepted = client.request("POST", "runs", body=body, key=args.idempotency_key)
            run_id = accepted.get("id")
            if not isinstance(run_id, str) or not run_id or run_id != run_id.strip():
                raise ValueError("The product API did not return an exact accepted run ID")
            _write(operation_path, {"binding": binding, "run_id": run_id})
    started = time.monotonic()
    while True:
        if candidate_path.exists():
            envelope = parse_object(candidate_path.read_bytes())
            if envelope.get("api_origin") != args.base_url:
                raise ValueError("The retained candidate belongs to another API origin")
            candidate, _ = read_product_receipt(candidate_path)
            if candidate.id != run_id or candidate.status != "completed":
                raise ValueError("The retained candidate belongs to another completed run")
        else:
            response = client.request("GET", "runs/" + quote(run_id, safe=""))
            if response.get("id") != run_id:
                raise ValueError("The product API returned another run")
            candidate = ProductRunReceipt.model_validate(response)
            if candidate.status == "completed":
                _write(candidate_path, {"schema_version": 1, "api_origin": args.base_url, "run": response})
        if candidate.status == "completed":
            result = comparison(
                baseline,
                candidate,
                baseline_position=args.baseline_position,
                candidate_position=args.candidate_position,
            )
            result.update(
                {
                    "baseline_receipt_sha256": baseline_hash,
                    "candidate_receipt_sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest(),
                }
            )
            _write(args.output, result)
            return result, int(result["status"] == "regression")
        if candidate.status in {"failed", "cancelled"}:
            result = {"status": "execution_failed", "candidate_run_id": run_id, "run_status": candidate.status}
            _write(args.output, result)
            return result, 2
        if candidate.status not in {"queued", "running"}:
            raise ValueError("The product API returned an unknown run status")
        if time.monotonic() - started >= args.timeout_seconds:
            result = {"status": "pending", "candidate_run_id": run_id}
            if args.request_file:
                result["operation"] = str(operation_path)
            _write(args.output, result)
            return result, 2
        time.sleep(args.poll_seconds)


def main() -> int:
    args = parse_args()
    client = None
    try:
        client = ProductEvalClient(args.base_url, os.environ.get("AGENTFLOW_TOKEN", ""))
        result, code = run(args, client=client)
    except IncomparableRuns as exc:
        result, code = {"status": "incomparable", "reason": str(exc)}, 2
        _write(args.output, result)
    except httpx.HTTPStatusError as exc:
        result, code = {"status": "request_failed", "http_status": exc.response.status_code}, 2
    except (ValueError, KeyError, OSError, httpx.RequestError) as exc:
        result, code = {"status": "invalid_receipt_or_request", "error_type": type(exc).__name__}, 2
    finally:
        if client is not None:
            client.close()
    print(json.dumps(result, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
