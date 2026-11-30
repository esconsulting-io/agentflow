"""Product evaluation API client and offline comparison of retained run receipts.

Run creation requires explicit model-call confirmation and a stable idempotency key.
The score, compare and calibrate commands never invoke a model or contact a deployment.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from framework.evals.calibration import HumanJudgeLabels, calibrate_product_judges
from framework.evals.regression import (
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
    parser.add_argument("--base-url", default=os.environ.get("AGENTFLOW_URL"))
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("preflight", "start"):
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
    if args.action not in {"score", "compare", "calibrate"} and not args.base_url:
        parser.error("--base-url or AGENTFLOW_URL is required for API actions")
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
    client = ProductEvalClient(args.base_url, os.environ.get("AGENTFLOW_TOKEN", ""))
    try:
        if args.action in {"preflight", "start"}:
            return client.request(
                "POST",
                "runs/preflight" if args.action == "preflight" else "runs",
                body=parse_object(args.request_file.read_bytes()),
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
                body={"verdict": args.verdict, "expected_revision": args.expected_revision},
            ), 0
        response = client.request("GET", run_path)
        if args.action == "snapshot":
            ProductRunReceipt.model_validate(response)
            receipt = {"schema_version": 1, "api_origin": args.base_url, "run": response}
            args.output.write_text(json.dumps(receipt, indent=2) + "\n")
            return {"run_id": response["id"], "output": str(args.output)}, 0
        return response, 0
    finally:
        client.close()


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
