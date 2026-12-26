"""A new per-question failure cannot be hidden by aggregate improvement or mismatched receipts."""

import copy
import hashlib
import json

import httpx
import pytest

from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.evals.regression import (
    IncomparableRuns,
    ProductRunReceipt,
    compare_product_runs,
    request_overrides_digest,
)
from scripts.eval import product


def receipt(run_id, verdicts=("pass", "fail")):
    contract = capture_judge_contract(
        instructions="Score substance", role="Judge only", response_format={}
    ).model_dump()
    return {
        "id": run_id,
        "status": "completed",
        "agent_configuration": {"fingerprint": "a" * 64},
        "questions": [
            {
                "position": position,
                "scenario_id": f"scenario-{position}",
                "turns": [{"question": "What happened?", "expected_answer": "A verified answer"}],
                "eval_environment": "generic",
                "tool_mocks": [],
                "candidate_attempts": [
                    {
                        "id": f"{run_id}-candidate-{position}",
                        "candidate_position": 0,
                        "attempt_number": 1,
                        "model_id": "candidate-model",
                        "reasoning": {"mode": "omitted"},
                        "request_overrides": None,
                        "status": "completed",
                        "judge_attempts": [
                            {
                                "id": f"{run_id}-judge-{position}",
                                "attempt_number": 1,
                                "model_id": "judge-model",
                                "reasoning": {"mode": "omitted"},
                                "status": "completed",
                                "verdict": {"verdict": verdict, "reason": "Evidence"},
                                "turn_verdicts": [{"turn": 1, "verdict": verdict, "reason": "Evidence"}],
                                "judge_contract": copy.deepcopy(contract),
                            }
                        ],
                    }
                ],
            }
            for position, verdict in enumerate(verdicts)
        ],
    }


@pytest.mark.parametrize("invalid", ["unversioned", "pending", "ambiguous", "position"])
def test_cli_score_refuses_unscored_product_evidence_without_contacting_a_judge(tmp_path, monkeypatch, capsys, invalid):
    run = receipt("scoring")
    candidate = run["questions"][0]["candidate_attempts"][0]
    judge = candidate["judge_attempts"][0]
    if invalid == "unversioned":
        judge["judge_contract"] = None
    elif invalid == "pending":
        judge["status"] = "pending"
    elif invalid == "ambiguous":
        candidate["judge_attempts"].append(copy.deepcopy(judge))
    snapshot = tmp_path / "product.json"
    snapshot.write_text(json.dumps({"schema_version": 1, "run": run}))
    args = product.parse_args(
        ["score", "--receipt", str(snapshot), "--candidate-position", "1" if invalid == "position" else "0"]
    )
    monkeypatch.setattr(product, "parse_args", lambda: args)
    monkeypatch.setattr(product, "ProductEvalClient", lambda *_: pytest.fail("Offline scoring contacted the API"))

    with pytest.raises(SystemExit) as result:
        product.main()

    assert result.value.code == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "incomparable"
    assert "questions" not in report


def test_cli_diff_fails_a_new_failed_question_even_when_the_pass_rate_is_unchanged(tmp_path, monkeypatch, capsys):
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    before.write_text(json.dumps({"schema_version": 1, "run": receipt("before")}))
    after.write_text(json.dumps({"schema_version": 1, "run": receipt("after", ("fail", "pass"))}))
    args = product.parse_args(["compare", "--baseline", str(before), "--candidate", str(after)])
    monkeypatch.setattr(product, "parse_args", lambda: args)
    with pytest.raises(SystemExit) as result:
        product.main()
    assert result.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["status"], report["regressions"], report["improvements"]) == ("regression", 1, 1)
    assert [item["regression"] for item in report["decisions"]] == [True, False]
    assert len(report["baseline_receipt_sha256"]) == len(report["candidate_receipt_sha256"]) == 64


@pytest.mark.parametrize(
    "drift", ["reference", "fixture", "effects", "configuration", "rubric", "unversioned", "judge", "partial", "turns"]
)
def test_incomparable_or_incomplete_evidence_cannot_pass(drift):
    baseline, candidate = receipt("baseline"), receipt("candidate")
    question = candidate["questions"][0]
    attempt = question["candidate_attempts"][0]
    judge = attempt["judge_attempts"][0]
    if drift == "reference":
        question["turns"][0]["expected_answer"] = "Changed reference"
    elif drift == "fixture":
        question["tool_mocks"] = [{"tool_name": "mutated-fixture"}]
    elif drift == "effects":
        question["tool_effects_mode"] = "isolated"
    elif drift == "configuration":
        candidate["agent_configuration"]["fingerprint"] = "b" * 64
    elif drift == "rubric":
        judge["judge_contract"] = capture_judge_contract(
            instructions="Other", role="Judge only", response_format={}
        ).model_dump()
    elif drift == "unversioned":
        judge["judge_contract"] = None
    elif drift == "judge":
        judge["model_id"] = "other-model"
    elif drift == "partial":
        judge["status"] = "unknown"
    else:
        judge["turn_verdicts"] = []
    with pytest.raises(IncomparableRuns):
        compare_product_runs(ProductRunReceipt.model_validate(baseline), ProductRunReceipt.model_validate(candidate))


def test_latest_rerun_is_scored_and_unversioned_older_attempts_are_not_silently_selected():
    baseline, candidate = receipt("baseline"), receipt("candidate")
    attempt = candidate["questions"][0]["candidate_attempts"][0]
    latest = copy.deepcopy(attempt["judge_attempts"][0])
    latest.update(id="latest", attempt_number=2, judge_contract=None)
    attempt["judge_attempts"].append(latest)
    with pytest.raises(IncomparableRuns, match="unversioned"):
        compare_product_runs(ProductRunReceipt.model_validate(baseline), ProductRunReceipt.model_validate(candidate))
    latest["judge_contract"] = copy.deepcopy(attempt["judge_attempts"][0]["judge_contract"])
    report = compare_product_runs(
        ProductRunReceipt.model_validate(baseline), ProductRunReceipt.model_validate(candidate)
    )
    assert report["status"] == "pass" and report["decisions"][0]["candidate_judge_id"] == "latest"


def test_start_requires_explicit_spend_confirmation_and_request_identity():
    with pytest.raises(SystemExit) as result:
        product.parse_args(
            ["--base-url", "https://example.test", "start", "--request-file", "run.json", "--idempotency-key", "key"]
        )
    assert result.value.code == 2


def test_product_client_preserves_server_request_identity_and_never_follows_a_redirect():
    observed = []

    def server(request):
        observed.append(request)
        return httpx.Response(307, headers={"Location": "https://other.test/credentials"})

    client = product.ProductEvalClient("https://example.test", "private-token", transport=httpx.MockTransport(server))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            client.request("POST", "runs", body={"question_set_ids": ["saved"]}, key="stable-request")
    finally:
        client.close()
    assert len(observed) == 1
    assert observed[0].url == "https://example.test/api/v1/evals/runs"
    assert observed[0].headers["Idempotency-Key"] == "stable-request"
    assert json.loads(observed[0].content) == {"question_set_ids": ["saved"]}


def test_calibration_cli_accepts_the_empty_current_review_export_as_diagnostic(tmp_path, monkeypatch, capsys):
    snapshot, labels = tmp_path / "product.json", tmp_path / "labels.json"
    snapshot.write_text(json.dumps({"schema_version": 1, "run": receipt("unreviewed")}))
    labels.write_text(json.dumps({"labels": []}))
    args = product.parse_args(["calibrate", "--receipt", str(snapshot), "--labels", str(labels)])
    monkeypatch.setattr(product, "parse_args", lambda: args)
    monkeypatch.setattr(product, "ProductEvalClient", lambda *_: pytest.fail("Offline calibration contacted the API"))

    with pytest.raises(SystemExit) as result:
        product.main()

    assert result.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert {key: report[key] for key in ("status", "label_count", "groups")} == {
        "status": "diagnostic",
        "label_count": 0,
        "groups": [],
    }
    assert report["receipt_sha256"] == [hashlib.sha256(snapshot.read_bytes()).hexdigest()]
    assert report["labels_sha256"] == hashlib.sha256(labels.read_bytes()).hexdigest()


def test_calibration_cli_uses_exact_product_attempts_and_separates_rubric_versions(tmp_path, monkeypatch, capsys):
    run = receipt("calibration", ("pass", "fail", "pass", "fail", "pass", "fail"))
    changed = capture_judge_contract(instructions="New rubric", role="Judge only", response_format={}).model_dump()
    run["questions"][4]["candidate_attempts"][0]["judge_attempts"][0]["judge_contract"] = changed
    # A later rejudge must not replace the exact attempt the human labelled.
    later = copy.deepcopy(run["questions"][0]["candidate_attempts"][0]["judge_attempts"][0])
    later.update(id="unlabelled-rejudge", attempt_number=2, judge_contract=None)
    run["questions"][0]["candidate_attempts"][0]["judge_attempts"].append(later)
    snapshot, labels = tmp_path / "product.json", tmp_path / "labels.json"
    snapshot.write_text(json.dumps({"schema_version": 1, "run": run}))
    annotations = [
        {
            "run_id": run["id"],
            "judge_attempt_id": f"calibration-judge-{i}",
            "annotator_id": "reviewer",
            "verdict": verdict,
        }
        for i, verdict in enumerate(("pass", "fail", "fail", "pass", "pass", "insufficient_evidence"))
    ]
    labels.write_text(json.dumps({"labels": annotations}))
    args = product.parse_args(["calibrate", "--receipt", str(snapshot), "--labels", str(labels)])
    monkeypatch.setattr(product, "parse_args", lambda: args)
    monkeypatch.setattr(product, "ProductEvalClient", lambda *_: pytest.fail("Offline calibration contacted the API"))
    with pytest.raises(SystemExit) as result:
        product.main()
    assert result.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "diagnostic" and report["label_count"] == 5
    assert report["abstentions"] == [annotations[-1]]
    older, newer = report["groups"]
    assert older["count"] == 4 and older["agreement"] == 0.5 and older["cohen_kappa"] == 0.0
    assert older["tpr"] == older["tnr"] == 0.5
    assert newer["tpr"] == 1.0 and newer["tnr"] is None
    assert older["confusion_matrix"] == {
        "both_pass": 1,
        "both_fail": 1,
        "judge_pass_human_fail": 1,
        "judge_fail_human_pass": 1,
    }
    assert newer["count"] == 1 and newer["agreement"] == 1.0 and newer["cohen_kappa"] is None
    assert older["judge_contract_sha256"] != newer["judge_contract_sha256"]
    assert older["labels"] == [
        {**label, "judge_verdict": verdict}
        for label, verdict in zip(annotations[:4], ("pass", "fail", "pass", "fail"), strict=True)
    ]
    assert len(report["receipt_sha256"][0]) == len(report["labels_sha256"]) == 64


@pytest.mark.parametrize("invalid", ["unknown", "unversioned", "pending", "duplicate_label", "duplicate_receipt"])
def test_product_calibration_refuses_unattributable_or_ambiguous_labels(invalid):
    from agentflow_core.evals.calibration import HumanJudgeLabels, calibrate_product_judges

    run = receipt("labelled")
    judge = run["questions"][0]["candidate_attempts"][0]["judge_attempts"][0]
    labels = [{"run_id": "labelled", "judge_attempt_id": judge["id"], "annotator_id": "reviewer", "verdict": "pass"}]
    if invalid == "unknown":
        labels[0]["judge_attempt_id"] = "missing"
    elif invalid == "unversioned":
        judge["judge_contract"] = None
    elif invalid == "pending":
        judge["status"] = "pending"
    elif invalid == "duplicate_label":
        labels.append({**labels[0], "annotator_id": "another-reviewer", "verdict": "fail"})
    runs = [ProductRunReceipt.model_validate(run)]
    if invalid == "duplicate_receipt":
        runs *= 2
    with pytest.raises(IncomparableRuns):
        calibrate_product_judges(runs, HumanJudgeLabels(labels=labels))


def test_product_comparison_does_not_ignore_persisted_candidate_request_overrides():
    before, after = receipt("parameters-before"), receipt("parameters-after")
    for run, maximum in ((before, 1000), (after, 2000)):
        for question in run["questions"]:
            question["candidate_attempts"][0]["request_overrides"] = {"max_tokens": maximum}
    with pytest.raises(IncomparableRuns, match="request settings"):
        compare_product_runs(ProductRunReceipt.model_validate(before), ProductRunReceipt.model_validate(after))

    # The public export binds the same settings without exposing their raw payload.
    for question in after["questions"]:
        candidate = question["candidate_attempts"][0]
        del candidate["request_overrides"]
        candidate["request_overrides_sha256"] = request_overrides_digest({"max_tokens": 1000})
    assert (
        compare_product_runs(ProductRunReceipt.model_validate(before), ProductRunReceipt.model_validate(after))[
            "status"
        ]
        == "pass"
    )

    for question in after["questions"]:
        del question["candidate_attempts"][0]["request_overrides_sha256"]
    historical = ProductRunReceipt.model_validate(after)
    assert historical.id == "parameters-after"  # Ordinary historical reads still work.
    with pytest.raises(IncomparableRuns, match="snapshot the saved run again"):
        compare_product_runs(ProductRunReceipt.model_validate(before), historical)

    candidate = after["questions"][0]["candidate_attempts"][0]
    candidate["request_overrides"] = {"max_tokens": 1000}
    candidate["request_overrides_sha256"] = request_overrides_digest({"max_tokens": 2000})
    with pytest.raises(IncomparableRuns, match="do not match"):
        compare_product_runs(ProductRunReceipt.model_validate(before), ProductRunReceipt.model_validate(after))


@pytest.mark.parametrize("archived_version", ["v3", "v7"])
def test_deterministic_multiturn_score_retains_only_failed_turns_and_cannot_hide_a_regression(archived_version):
    from agentflow_core.evals.regression import ProductRunReceipt, compare_product_runs, product_scoring_receipt

    before = receipt("before", ("pass",))
    before["questions"][0]["turns"].append({"question": "Verify again", "expected_answer": "Verified"})
    before_judge = before["questions"][0]["candidate_attempts"][0]["judge_attempts"][0]
    before_judge["turn_verdicts"].append({"turn": 2, "verdict": "pass", "reason": "Evidence"})
    after = copy.deepcopy(before)
    after["id"] = "after"
    judge = after["questions"][0]["candidate_attempts"][0]["judge_attempts"][0]
    judge["verdict"] = {"verdict": "fail", "method": "tool_requirements", "reason": "Missing required read"}
    judge["turn_verdicts"] = [{"turn": 2, "verdict": "fail", "reason": "Missing required read"}]
    candidate = ProductRunReceipt.model_validate(after)
    assert product_scoring_receipt(candidate, candidate_position=0).questions[0].verdict == "fail"
    comparison = compare_product_runs(ProductRunReceipt.model_validate(before), candidate)
    assert comparison["status"] == "regression"
    # Archived deterministic failures stay readable, but changing the rubric invalidates a paired gate.
    contract = judge["judge_contract"]
    contract["serialization_version"] = f"agentflow-judge-json-sections/{archived_version}"
    contract.pop("sha256")
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    contract["sha256"] = hashlib.sha256(encoded).hexdigest()
    archived = ProductRunReceipt.model_validate(after)
    assert product_scoring_receipt(archived, candidate_position=0).questions[0].verdict == "fail"
    with pytest.raises(IncomparableRuns, match="serialization changed"):
        compare_product_runs(ProductRunReceipt.model_validate(before), archived)

    judge["verdict"]["method"] = "model"
    with pytest.raises(IncomparableRuns, match="per-turn evidence"):
        product_scoring_receipt(ProductRunReceipt.model_validate(after), candidate_position=0)


@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_repeating_questions_does_not_shrink_population_uncertainty(verdict):
    from math import log, sqrt

    from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink
    from agentflow_core.evals.trials import trial_summary

    intervals = []
    for repeats in (1, 5):
        raw = receipt(f"trials-{repeats}", (verdict,) * (4 * repeats))
        for index, question in enumerate(raw["questions"]):
            group = index // repeats
            question["scenario_id"] = f"independent-{group}"
            question["turns"][0]["question"] = f"Question {group}"
        link = EvaluationLabRunLink(
            run_id=raw["id"],
            attempt_id="source",
            session_id="session",
            candidate_ids=["candidate"],
            scope="question_set",
            baseline_candidate_position=0,
            source_config_fingerprint="a" * 64,
            trials_per_question=repeats,
        )
        summary = trial_summary(ProductRunReceipt.model_validate(raw), link)
        assert summary.status == "available"
        assert summary.question_count == 4
        [candidate] = summary.candidates
        assert candidate.samples == 4 * repeats
        assert candidate.interval_method == "question_hoeffding"
        intervals.append((candidate.confidence_lower, candidate.confidence_upper))
    radius = sqrt(log(40) / 8)
    expected = (1 - radius, 1) if verdict == "pass" else (0, radius)
    assert intervals[0] == pytest.approx(expected)
    assert intervals[1] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("cap", "remaining", "status"),
    [("15", "2", "preflight_passed"), (None, "2", "missing_budget_cap"), ("15", "0", "budget_exhausted")],
)
def test_profile_smoke_uses_only_selected_proxy_and_preflight(monkeypatch, tmp_path, cap, remaining, status):
    monkeypatch.setenv("AGENTFLOW_URL", "https://wrong.test")
    monkeypatch.setenv("AGENTFLOW_TOKEN", "unrelated")
    request = tmp_path / "request.json"
    request.write_text('{"name":"private"}')

    def cli(command, **kwargs):
        assert command == ["agentflow", "evals", "preflight", "--profile=dev", "--request-file", "-"]
        assert json.loads(kwargs["input"]) == {"name": "private"}
        return product.subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "profile": "dev",
                    "endpoint": "https://example.test/api/agentflow",
                    "tenant": "team",
                    "result": {
                        "candidate_slots": 3,
                        "judge_slots": 3,
                        "max_cost_usd": cap,
                        "budget_status": "available",
                        "shared_budget": None,
                        "user_budget": {"remaining_usd": remaining},
                        "tool_effects_to_acknowledge": [],
                    },
                }
            ).encode(),
        )

    monkeypatch.setattr(product.subprocess, "run", cli)
    output, code = product.run(product.parse_args(["--profile", "dev", "smoke", "--request-file", str(request)]))
    assert output["status"] == status
    if status == "preflight_passed":
        assert code == 0 and output["tenant"] == "team" and output["endpoint"] == "https://example.test/api/agentflow"
    else:
        assert code == 3


def test_completed_batch_can_have_no_answers_but_negative_verdict_is_valid_execution(monkeypatch):
    batch = receipt("r", verdicts=("fail",))
    batch["candidates"] = [{}]
    attempt = batch["questions"][0]["candidate_attempts"][0]
    monkeypatch.setattr(product, "_api_request", lambda _args: (batch, 0))
    args = product.parse_args(["--profile", "dev", "verify-run", "--run-id", "r"])
    assert product.run(args) == ({"status": "executed", "judged": 1}, 0)
    # Retrying a judge must not hide a new failure behind an old verdict.
    judge = attempt["judge_attempts"][0]
    attempt["judge_attempts"].append(dict(judge, attempt_number=2, status="failed", verdict=None))
    assert product.run(args)[1] == 3
    attempt.update(status="failed", judge_attempts=[])
    assert product.run(args)[1] == 3


def test_profile_rejection_never_falls_back_to_environment_token_or_prints_response(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_TOKEN", "unrelated")

    def denied(command, **_kwargs):
        return product.subprocess.CompletedProcess(
            command, 3, stdout=b'{"status":"request_failed","http_status":403,"detail":"private"}', stderr=b"private"
        )

    monkeypatch.setattr(product.subprocess, "run", denied)
    assert product.run(product.parse_args(["--profile", "dev", "access"])) == (
        {"status": "request_failed", "http_status": 403},
        3,
    )
    with pytest.raises(SystemExit):
        product.parse_args(["--profile", "dev", "--base-url", "https://another.test", "access"])
