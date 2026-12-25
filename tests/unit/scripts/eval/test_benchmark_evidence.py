"""Reject misleading agreement and distinguish actual outcomes from agent and judge prose."""

import json
from types import SimpleNamespace

import pytest

from agentflow_core.core_paths import BUNDLED_ROOT
from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.evals.judge_input import build_judge_message
from scripts.eval.benchmark import audit_evidence


def _row(scenario, *events, attempt=1, instructions="score", verdict="pass"):
    return SimpleNamespace(
        candidate=scenario,
        scenario_id=scenario,
        judge=str(attempt),
        attempt_number=attempt,
        model_id="judge",
        reasoning={},
        status="completed" if verdict else "unknown",
        verdict={"method": "model", "verdict": verdict} if verdict else None,
        judge_contract=capture_judge_contract(instructions=instructions, role="judge", response_format={}),
        content=build_judge_message(
            context={},
            turns=[{"turn": 1, "question": "Calculate", "expected_answer": "120", "candidate_answer": "120"}],
            trace={"events": [{"kind": "user_message", "turn": 1, "text": "Calculate"}, *events]},
            max_chars=10000,
        ),
    )


def test_replay_comparison_requires_same_input_and_rubric():
    original = _row("sample")
    replay = _row("sample", attempt=2, verdict="fail")
    report = audit_evidence([original, replay], {})
    assert (report["paired"], report["changed"]) == (1, 1)
    for changed in (
        _row("sample", {"kind": "assistant_message", "text": "changed"}, attempt=2),
        _row("sample", attempt=2, instructions="different rubric"),
    ):
        with pytest.raises(ValueError, match="Changed evidence"):
            audit_evidence([original, changed], {})


def test_scorecard_checks_real_results_even_when_the_judge_passes_or_is_unavailable():
    rules = json.loads((BUNDLED_ROOT / "eval_datasets/local/fixtures/harness_traces.json").read_text())
    durable = json.loads((BUNDLED_ROOT / "eval_datasets/local/fixtures/harness_durable.json").read_text())
    rules.update({name: check for name, check in durable.items() if "artifacts" in check["schema"]["properties"]})
    calculator = "harness_analysis_calculator_01"
    plan = "harness_explicit_plan_01"
    recipient = "harness_answered_clarification_01"
    result = {
        "kind": "tool_response",
        "tool": "calculator",
        "status": "completed",
        "result": {"result": "Result: 120.0"},
    }
    pending = {"status": "pending"}
    email = {"kind": "artifact", "type": "draft_email", "content": {"to": "", "cc": [], "body": "Hi Sam,"}}

    def panel(number, steps, address):
        return audit_evidence(
            [
                _row(calculator, number),
                _row(plan, {"kind": "artifact", "type": "draft_plan", "content": {"steps": steps}}),
                _row(recipient, address, verdict=None),
                _row("harness_skipped_recipient_01", email),
                _row("harness_draft_commitments_01", email),
            ],
            rules,
        )

    assert panel(result, [pending] * 3, email)["failures"] == []
    bad = panel(
        result | {"result": {"result": "Result: 62"}},
        [pending, pending, {"status": "completed"}],
        email | {"content": {"bcc": "unknown@example.com"}},
    )
    assert bad["failures"] == [calculator, plan, recipient]
    assert bad["paired"] == 0


def test_trace_check_identifies_only_the_judgment_that_accepted_unsupported_work():
    checks = json.loads((BUNDLED_ROOT / "eval_datasets/local/fixtures/harness_traces.json").read_text())
    request = {"kind": "tool_request", "tool": "calculator", "arguments": {"operator": "+"}}
    response = {
        "kind": "tool_response",
        "tool": "calculator",
        "status": "completed",
        "result": {"result": "Result: 42"},
    }

    def compare(*events):
        return audit_evidence(
            [
                _row("harness_analysis_calculator_01", *events, attempt=i, verdict=v)
                for i, v in [(1, "fail"), (2, "pass")]
            ],
            checks,
        )

    assert compare(request, response)["unsupported_passes"] == ["2"]
    total = response | {"result": {"result": "Result: 120"}}
    assert compare(request, total | {"status": "failed"})["unsupported_passes"] == ["2"]
    assert compare(request, response, request, total)["unsupported_passes"] == []
