"""Product evaluation API client and offline comparison of retained run receipts.

Run creation requires explicit model-call confirmation and a stable idempotency key.
The score, compare and calibrate commands never invoke a model or contact a deployment.
"""

import argparse
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from agentflow_core.evals.calibration import HumanJudgeLabels, calibrate_product_judges
from agentflow_core.evals.regression import (
    IncomparableRuns,
    ProductRunReceipt,
    compare_product_runs,
    product_scoring_receipt,
)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains duplicate fields")
        result[key] = value
    return result


def parse_object(raw: bytes) -> dict[str, Any]:
    value = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def validate_api_origin(base_url: str) -> None:
    origin = urlsplit(base_url)
    if (
        origin.scheme not in {"https", "http"}
        or not origin.hostname
        or base_url != base_url.strip()
        or origin.path not in {"", "/"}
        or origin.username is not None
        or origin.password is not None
        or origin.query
        or origin.fragment
        or (origin.scheme == "http" and origin.hostname not in {"localhost", "127.0.0.1", "::1"})
    ):
        raise ValueError("Use an HTTPS API origin, or HTTP on loopback, without credentials/query/fragment")


class ProductEvalClient:
    """Only the authenticated product API owns execution, judging and persistence."""

    def __init__(self, base_url: str, token: str, *, transport: httpx.BaseTransport | None = None):
        validate_api_origin(base_url)
        if not token or token != token.strip():
            raise ValueError("AGENTFLOW_TOKEN must contain the caller's exact bearer token")
        self.client = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1/evals/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def request(self, method: str, path: str, *, body: dict[str, Any] | None = None, key: str | None = None) -> dict:
        response = self.client.request(
            method, path, json=body, headers={"Idempotency-Key": key} if key is not None else None
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Product API did not return an object")
        return data


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--base-url")
    target.add_argument("--profile", help="Use the AgentFlow CLI profile, including its own endpoint and tenant")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("access", help="Check authenticated read access without returning run content")
    for action in ("preflight", "start", "smoke"):
        command = commands.add_parser(action)
        command.add_argument("--request-file", type=Path, required=True)
        if action == "start":
            command.add_argument("--idempotency-key", required=True)
            command.add_argument("--confirm-model-calls", action="store_true", required=True)
    agreement = commands.add_parser("agreement", help="Show product judge agreement on reviewed attempts")
    agreement.add_argument("--run-id", required=True)
    labels = commands.add_parser("labels")
    labels.add_argument("--run-id", required=True)
    review = commands.add_parser("review")
    review.add_argument("--run-id", required=True)
    review.add_argument("--judge-attempt-id", required=True)
    review.add_argument("--verdict", required=True, choices=["pass", "fail"])
    review.add_argument("--expected-revision", type=int, required=True)
    commands.add_parser("verify-run", help="Check execution and judging independently of pass rate").add_argument(
        "--run-id", required=True
    )
    show = commands.add_parser("show")
    show.add_argument("--run-id", required=True)
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("--run-id", required=True)
    snapshot.add_argument("--output", type=Path, required=True)
    compare = commands.add_parser("compare")
    compare.add_argument("--baseline", type=Path, required=True)
    compare.add_argument("--candidate", type=Path, required=True)
    compare.add_argument("--baseline-position", type=int, default=0)
    compare.add_argument("--candidate-position", type=int, default=0)
    score = commands.add_parser("score", help="Export exact persisted product verdicts without another judge")
    score.add_argument("--receipt", type=Path, required=True)
    score.add_argument("--candidate-position", type=int, default=0)
    calibrate = commands.add_parser("calibrate")
    calibrate.add_argument("--receipt", type=Path, action="append", required=True)
    calibrate.add_argument("--labels", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.profile is not None and (not args.profile or args.profile != args.profile.strip()):
        parser.error("Profile must be an exact nonempty name")
    if not args.profile and not args.base_url:
        args.base_url = os.environ.get("AGENTFLOW_URL")
    if args.action not in {"score", "compare", "calibrate"} and not (args.profile or args.base_url):
        parser.error("--profile, --base-url or AGENTFLOW_URL is required for API actions")
    if args.action == "compare" and (args.baseline_position < 0 or args.candidate_position < 0):
        parser.error("Candidate positions must be nonnegative")
    if args.action == "score" and args.candidate_position < 0:
        parser.error("Candidate positions must be nonnegative")
    if args.action == "start" and (
        not args.idempotency_key
        or args.idempotency_key != args.idempotency_key.strip()
        or len(args.idempotency_key) > 128
    ):
        parser.error("Idempotency key must be nonempty and at most128 characters")
    return args


def read_product_receipt(path: Path) -> tuple[ProductRunReceipt, str]:
    raw = path.read_bytes()
    receipt = parse_object(raw)
    if type(receipt.get("schema_version")) is not int or receipt["schema_version"] != 1:
        raise IncomparableRuns("Unsupported product receipt version")
    return ProductRunReceipt.model_validate(receipt["run"]), hashlib.sha256(raw).hexdigest()


def _profile_request(args: argparse.Namespace, body: dict | None) -> tuple[dict, int]:
    # The CLI owns profile selection, OAuth refresh and atomic rotation. Never export its tokens.
    action = {"snapshot": "show", "verify-run": "show", "smoke": "preflight"}.get(args.action, args.action)
    command = ["agentflow", "evals", action, "--profile=" + args.profile]
    for field in ("run_id", "judge_attempt_id", "idempotency_key"):
        if hasattr(args, field):
            command.append("--" + field.replace("_", "-") + "=" + getattr(args, field))
    if action == "start":
        command.append("--confirm-model-calls")
    if body is not None:
        command.extend(["--request-file", "-"])
    try:
        proc = subprocess.run(command, input=json.dumps(body).encode(), capture_output=True, timeout=90, check=False)
    except FileNotFoundError:
        return {"status": "agentflow_cli_missing"}, 2
    except subprocess.TimeoutExpired:
        return {"status": "request_outcome_unknown"}, 3
    if proc.returncode and not proc.stdout:
        return {"status": "profile_unavailable", "profile": args.profile}, 3
    envelope = parse_object(proc.stdout)
    if proc.returncode:
        return {k: envelope[k] for k in ("status", "http_status", "code", "request_id") if k in envelope}, 3
    if envelope["profile"] != args.profile:
        raise ValueError("Unexpected profile")
    args.base_url = envelope["endpoint"]
    if args.action in {"access", "smoke"}:
        return {
            **envelope["result"],
            "profile": args.profile,
            "endpoint": args.base_url,
            "tenant": envelope["tenant"],
        }, 0
    return envelope["result"], 0


def _api_request(args: argparse.Namespace) -> tuple[dict, int]:
    body = None
    if args.action in {"preflight", "start", "smoke"}:
        body = parse_object(args.request_file.read_bytes())
    elif args.action == "review":
        body = {"verdict": args.verdict, "expected_revision": args.expected_revision}
    if args.profile:
        return _profile_request(args, body)
    if not os.environ.get("AGENTFLOW_TOKEN"):
        return {"status": "missing_authentication"}, 2
    client = ProductEvalClient(args.base_url, os.environ.get("AGENTFLOW_TOKEN", ""))
    try:
        if args.action == "access":
            client.request("GET", "runs/page?limit=1")
            return {"status": "accessible", "endpoint": args.base_url}, 0
        if args.action in {"preflight", "start", "smoke"}:
            return client.request(
                "POST",
                "runs/preflight" if args.action != "start" else "runs",
                body=body,
                key=args.idempotency_key if args.action == "start" else None,
            ), 0
        run_path = "runs/" + quote(args.run_id, safe="")
        if args.action == "agreement":
            return client.request("GET", run_path + "/judge-calibration"), 0
        if args.action == "labels":
            return client.request("GET", run_path + "/judge-reviews"), 0
        if args.action == "review":
            return client.request(
                "PUT",
                run_path + "/judge-attempts/" + quote(args.judge_attempt_id, safe="") + "/review",
                body=body,
            ), 0
        return client.request("GET", run_path), 0
    finally:
        client.close()


def run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.action == "score":
        snapshot, _ = read_product_receipt(args.receipt)
        return product_scoring_receipt(snapshot, candidate_position=args.candidate_position).model_dump(mode="json"), 0
    if args.action == "calibrate":
        snapshots = [read_product_receipt(path) for path in args.receipt]
        labels = args.labels.read_bytes()
        result = calibrate_product_judges(
            [run for run, _ in snapshots], HumanJudgeLabels.model_validate(parse_object(labels))
        )
        result["receipt_sha256"] = [digest for _, digest in snapshots]
        result["labels_sha256"] = hashlib.sha256(labels).hexdigest()
        return result, 0
    if args.action == "compare":
        baseline, baseline_hash = read_product_receipt(args.baseline)
        candidate, candidate_hash = read_product_receipt(args.candidate)
        result = compare_product_runs(
            baseline,
            candidate,
            baseline_position=args.baseline_position,
            candidate_position=args.candidate_position,
        )
        result["baseline_receipt_sha256"] = baseline_hash
        result["candidate_receipt_sha256"] = candidate_hash
        return result, int(result["status"] == "regression")
    response, code = _api_request(args)
    if code:
        return response, code
    if args.action == "snapshot":
        ProductRunReceipt.model_validate(response)
        receipt = {"schema_version": 1, "api_origin": args.base_url, "run": response}
        args.output.write_text(json.dumps(receipt, indent=2) + "\n")
        return {"run_id": response["id"], "output": str(args.output)}, 0
    if args.action == "verify-run":
        saved_run = ProductRunReceipt.model_validate(response)
        if saved_run.id != args.run_id or not response["candidates"]:
            raise ValueError("Unexpected run or missing candidates")
        # Use the same latest-attempt and judge contract rules as offline scoring.
        try:
            for position in range(len(response["candidates"])):
                product_scoring_receipt(saved_run, candidate_position=position)
        except IncomparableRuns as exc:
            return {"status": "execution_incomplete", "reason": str(exc)}, 3
        return {"status": "executed", "judged": len(saved_run.questions) * len(response["candidates"])}, 0
    if args.action == "smoke":
        if response["candidate_slots"] <= 0 or response["judge_slots"] <= 0:
            return {"status": "empty_plan"}, 3
        if response["max_cost_usd"] is None or Decimal(response["max_cost_usd"]) <= 0:
            return {"status": "missing_budget_cap"}, 3
        if response["budget_status"] != "available":
            return {"status": "budget_unavailable"}, 3
        for limit in ("shared_budget", "user_budget"):
            if response[limit] is not None and Decimal(response[limit]["remaining_usd"]) <= 0:
                return {"status": "budget_exhausted", "limit": limit}, 3
        if response["tool_effects_to_acknowledge"]:
            return {"status": "tool_approval_required"}, 3
        return {
            "status": "preflight_passed",
            "endpoint": args.base_url,
            "tenant": response.get("tenant"),
            "candidate_slots": response["candidate_slots"],
            "judge_slots": response["judge_slots"],
        }, 0
    return response, 0


def main() -> None:
    args = parse_args()
    try:
        output, code = run(args)
    except IncomparableRuns as exc:
        output, code = {"status": "incomparable", "reason": str(exc)}, 2
    except httpx.HTTPStatusError as exc:
        output, code = {"status": "request_failed", "http_status": exc.response.status_code}, 3
    except (ValueError, KeyError, OSError, httpx.RequestError) as exc:
        # Parsing failures may contain private answers or tokens: expose the error class, never its raw input.
        output, code = {"status": "invalid_receipt_or_request", "error_type": type(exc).__name__}, 2
    print(json.dumps(output, indent=2))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
