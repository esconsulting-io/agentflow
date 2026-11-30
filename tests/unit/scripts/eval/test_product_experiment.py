"""One product execution/judge survives CLI interruption without a second paid path."""

import json
from types import SimpleNamespace

import httpx
import pytest

from scripts.eval import experiment
from scripts.eval.product import ProductEvalClient
from tests.unit.scripts.eval.test_product_regression import receipt


def arguments(tmp_path, *extra):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"schema_version": 1, "run": receipt("baseline")}))
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"question_set_ids": ["saved"], "agent_id": "source", "max_cost_usd": "0.25"}))
    return experiment.parse_args(
        [
            "--base-url",
            "https://eval.test",
            "--baseline",
            str(baseline),
            "--request-file",
            str(request),
            "--idempotency-key",
            "reviewed-operation",
            "--confirm-model-calls",
            "--output",
            str(tmp_path / "report.json"),
            *extra,
        ]
    )


def test_real_experiment_consumer_recovers_lost_acceptance_and_reads_saved_judgments_without_replay(tmp_path):
    args = arguments(tmp_path)
    requests, accepted = [], {}

    def server(request):
        requests.append((request.method, request.url.path, request.headers.get("Idempotency-Key")))
        if request.url.path.endswith("/preflight"):
            return httpx.Response(200, json={"budget_status": "available", "max_cost_usd": "0.25"})
        if request.method == "POST":
            key = request.headers["Idempotency-Key"]
            if key not in accepted:
                accepted[key] = "candidate"
                raise httpx.ReadTimeout("Acceptance response lost", request=request)
            return httpx.Response(202, json={"id": accepted[key], "status": "queued"})
        return httpx.Response(200, json=receipt("candidate", ("fail", "pass")))

    client = ProductEvalClient(args.base_url, "test-user-token", transport=httpx.MockTransport(server))
    try:
        with pytest.raises(httpx.ReadTimeout):
            experiment.run(args, client=client)
        assert len(accepted) == 1
        recovery = json.loads(args.output.with_suffix(".operation.json").read_text())
        assert recovery["run_id"] is None and "test-user-token" not in json.dumps(recovery)
        result, code = experiment.run(args, client=client)
        assert code == 1 and (result["regressions"], result["improvements"]) == (1, 1)
        assert len(accepted) == 1
        assert requests.count(("POST", "/api/v1/evals/runs/preflight", None)) == 1
        assert json.loads(args.output.with_suffix(".operation.json").read_text())["run_id"] == "candidate"
        post_count = len([row for row in requests if row[:2] == ("POST", "/api/v1/evals/runs")])
        completed_requests = len(requests)
        again, again_code = experiment.run(args, client=client)
        assert again == result and again_code == code
        assert len(requests) == completed_requests, "Reopening a completed report must not replace its scored attempts"
        assert len([row for row in requests if row[:2] == ("POST", "/api/v1/evals/runs")]) == post_count
        assert {path for _, path, _ in requests} == {
            "/api/v1/evals/runs/preflight",
            "/api/v1/evals/runs",
            "/api/v1/evals/runs/candidate",
        }
        args.request_file.write_text(json.dumps({"max_cost_usd": "0.50"}))
        count = len(requests)
        with pytest.raises(ValueError, match="another reviewed request"):
            experiment.run(args, client=client)
        assert len(requests) == count
    finally:
        client.close()


def test_unversioned_baseline_or_unavailable_cap_never_starts_and_existing_run_review_is_read_only(tmp_path):
    args = arguments(tmp_path)
    requests = []

    def server(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(200, json={"budget_status": "unavailable", "max_cost_usd": "0.25"})
        return httpx.Response(200, json=receipt("candidate"))

    client = ProductEvalClient(args.base_url, "test-user-token", transport=httpx.MockTransport(server))
    try:
        with pytest.raises(ValueError, match="available capped execution"):
            experiment.run(args, client=client)
        assert requests == [("POST", "/api/v1/evals/runs/preflight")]
        args.request_file = None
        args.candidate_run_id = "candidate"
        result, code = experiment.run(args, client=client)
        assert result["status"] == "pass" and code == 0
        assert requests[-1] == ("GET", "/api/v1/evals/runs/candidate")
        prior = receipt("baseline")
        prior["questions"][0]["candidate_attempts"][0]["judge_attempts"][0]["judge_contract"] = None
        args.baseline.write_text(json.dumps({"schema_version": 1, "run": prior}))
        count = len(requests)
        with pytest.raises(ValueError, match="unversioned"):
            experiment.run(args, client=client)
        assert len(requests) == count
        prior = receipt("baseline")
        for question in prior["questions"]:
            del question["candidate_attempts"][0]["request_overrides"]
        args.baseline.write_text(json.dumps({"schema_version": 1, "run": prior}))
        args.request_file = tmp_path / "request.json"
        args.candidate_run_id = None
        with pytest.raises(ValueError, match="snapshot the saved run again"):
            experiment.run(args, client=client)
        assert len(requests) == count, "Missing baseline settings must be detected before any paid run or preflight"
    finally:
        client.close()


@pytest.mark.parametrize("status", ["queued", "failed", "cancelled"])
def test_pending_or_failed_existing_execution_retains_its_id_without_rerun_or_rejudge(tmp_path, monkeypatch, status):
    args = arguments(tmp_path)
    args.request_file = None
    args.candidate_run_id = "candidate"
    args.timeout_seconds = 1
    clock = iter([0, 2])
    monkeypatch.setattr(
        experiment,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: pytest.fail("Unexpected wait")),
    )
    methods = []

    def server(request):
        methods.append(request.method)
        return httpx.Response(200, json={**receipt("candidate"), "status": status})

    client = ProductEvalClient(args.base_url, "test-user-token", transport=httpx.MockTransport(server))
    try:
        result, code = experiment.run(args, client=client)
        assert result["candidate_run_id"] == "candidate" and code == 2
        assert result["status"] == ("pending" if status == "queued" else "execution_failed")
        assert methods == ["GET"]
        assert json.loads(args.output.read_text()) == result
    finally:
        client.close()
