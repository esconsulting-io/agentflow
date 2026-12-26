from __future__ import annotations

import json

import pytest

from agentflow_core.database.base import ArtifactData
from agentflow_core.evals.datasets import QuestionTurn
from agentflow_core.evals.judge_contract import InsufficientJudgeEvidence, parse_judge_reply
from agentflow_core.evals.judge_input import (
    JUDGE_INSTRUCTIONS,
    JUDGE_SECTION_HEADINGS,
    JudgeTurn,
    build_judge_message,
    curated_judge_trace,
    tool_requirement_failures,
)


def test_tool_contracts_use_their_own_turn_and_include_delegated_calls() -> None:
    """An earlier read cannot satisfy a later read requirement; child writes cannot escape forbidden checks."""
    turns = [
        QuestionTurn(question="Read", expected_answer="Read", required_tool_calls=["get_account", "RecordsAgent"]),
        QuestionTurn(
            question="Check again",
            expected_answer="Read",
            required_tool_calls=["get_account"],
            forbidden_tool_calls=["send_email"],
        ),
    ]
    trace = {
        "events": [
            {"kind": "user_message", "turn": 1},
            {"kind": "sub_agent_request", "sub_agent": "RecordsAgent"},
            {"kind": "tool_request", "tool": "get_account", "agent": "RecordsAgent"},
            {"kind": "user_message", "turn": 2},
            {"kind": "sub_agent_request", "sub_agent": "EmailsAgent"},
            {"kind": "tool_request", "tool": "send_email", "agent": "EmailsAgent"},
        ]
    }
    assert tool_requirement_failures(turns, trace) == {
        2: "Required tools were not called: get_account. Forbidden tools were called: send_email."
    }


def _usage(call_id: str, created_at: str) -> dict:
    return {
        "call_id": call_id,
        "agent_name": "MainAgent",
        "model_name": "openai/gpt-5.4-mini",
        "duration_ms": 100,
        "created_at": created_at,
        "accounting_contract_version": 1,
        "total_cost_usd": "0.01",
        "adjustments": [],
    }


def _part(seq: int, root_call_id: str, part_type: str, **fields) -> dict:
    return {
        "seq": seq,
        "root_call_id": root_call_id,
        "call_id": root_call_id,
        "parent_call_id": None,
        "part_type": part_type,
        "content": None,
        "tool_name": None,
        "input_data": None,
        "output_data": None,
        "error_info": None,
        "status": None,
        "duration_ms": None,
        "extra_metadata": {},
        **fields,
    }


def _sections(message: str) -> dict[str, object]:
    lines = message.split("\n")
    sections = lines[lines.index(f"## {JUDGE_SECTION_HEADINGS[0]}") :]
    assert sections[0::3] == [f"## {heading}" for heading in JUDGE_SECTION_HEADINGS]
    return dict(zip(JUDGE_SECTION_HEADINGS, (json.loads(body) for body in sections[1::3]), strict=True))


def test_two_turn_judge_input_lists_both_turns_in_order_and_marks_each_turn_in_the_trace() -> None:
    """Fails when the judge sees only one turn, sees the turns out of order or paired with the wrong expected
    answer, or cannot tell where the second turn's trace begins."""
    turns = [
        JudgeTurn(turn=1, question="Find Acme.", expected_answer="David Park.", candidate_answer="David Park is it."),
        JudgeTurn(turn=2, question="Email them.", expected_answer="A draft.", candidate_answer="Drafted."),
    ]
    trace = {
        "calls": [
            {
                "usage": _usage("root-1", "2026-09-29T10:00:01+00:00"),
                "child_parts": [
                    _part(
                        2, "root-1", "agent_text", content="David Park is it.", extra_metadata={"final_response": True}
                    ),
                    _part(
                        1,
                        "root-1",
                        "tool_request",
                        call_id="t1",
                        parent_call_id="root-1",
                        tool_name="find_account",
                        input_data={"name": "Acme"},
                    ),
                    _part(
                        65536,
                        "root-1",
                        "tool_response",
                        call_id="t1",
                        parent_call_id="root-1",
                        tool_name="find_account",
                        status="completed",
                        output_data={"contact": "Jordan Lee"},
                        duration_ms=3,
                    ),
                ],
            },
            {
                "usage": _usage("root-2", "2026-09-29T10:00:02+00:00"),
                "child_parts": [
                    _part(3, "root-2", "agent_text", content="Drafted.", extra_metadata={"final_response": True}),
                ],
            },
        ]
    }

    sections = _sections(
        build_judge_message(
            context={"agent": "MainAgent"},
            turns=turns,
            trace=curated_judge_trace(trace, [], [turn["question"] for turn in turns]),
            max_chars=200_000,
        )
    )

    assert sections["Turns"] == turns
    assert sections["Context"] == {}
    judge_trace = sections["Candidate trace"]
    # A successful lookup can contradict the candidate. The judge needs both sides of that conflict.
    assert judge_trace["events"][1]["arguments"] == {"name": "Acme"}
    assert judge_trace["events"][2]["result"] == {"contact": "Jordan Lee"}
    assert judge_trace["artifacts"] == []
    assert {event["agent"] for event in judge_trace["events"] if "agent" in event} == {"Agent 1"}
    assert all("duration_ms" not in event and "cost_usd" not in event for event in judge_trace["events"])
    assert trace["calls"][0]["usage"]["model_name"] == "openai/gpt-5.4-mini"
    assert [
        (event["kind"], event.get("turn"), event.get("text")) for event in sections["Candidate trace"]["events"]
    ] == [
        ("user_message", 1, "Find Acme."),
        ("tool_request", None, None),
        ("tool_response", None, None),
        ("final_response", None, "David Park is it."),
        ("user_message", 2, "Email them."),
        ("final_response", None, "Drafted."),
    ]


def test_trace_with_more_agent_turns_than_question_turns_is_rejected() -> None:
    trace = {
        "calls": [
            {
                "usage": _usage(f"root-{n}", "2026-09-29T10:00:01+00:00"),
                "child_parts": [_part(n, f"root-{n}", "agent_text", content="x")],
            }
            for n in (1, 2)
        ]
    }

    with pytest.raises(ValueError, match="2 agent turns but the question has 1"):
        curated_judge_trace(trace, [], ["Only turn."])


def test_judge_trace_excludes_internal_approval_artifacts_but_keeps_candidate_artifacts() -> None:
    approval = ArtifactData(
        id="approval_1",
        conversation_id="conv_1",
        artifact_type="approval_request",
        content={"user_id": "audit-owner", "tool_name": "update_tasks"},
    )
    candidate = ArtifactData(
        id="answer_1",
        conversation_id="conv_1",
        artifact_type="table",
        content={"rows": [{"status": "open"}]},
    )
    trace = curated_judge_trace({"calls": []}, [approval, candidate], ["Read the task"])
    message = build_judge_message(
        context={},
        turns=[JudgeTurn(turn=1, question="Read the task", expected_answer="Open", candidate_answer="See table")],
        trace=trace,
        max_chars=200_000,
    )
    assert "audit-owner" not in message
    assert _sections(message)["Candidate trace"] == {
        "events": [{"kind": "user_message", "turn": 1, "text": "Read the task"}],
        "artifacts": [
            {"kind": "artifact", "id": "answer_1", "type": "table", "content": {"rows": [{"status": "open"}]}}
        ],
    }


def test_missing_root_cannot_shift_a_later_tool_request_to_the_first_turn() -> None:
    trace = {
        "calls": [
            {
                "usage": _usage("second", "2026-09-29T10:00:01+00:00"),
                "child_parts": [_part(1, "second", "tool_request", tool_name="send_email")],
            }
        ]
    }
    with pytest.raises(InsufficientJudgeEvidence):
        curated_judge_trace(trace, [], ["Draft only", "Now send it"])


@pytest.mark.parametrize("turn", ["true", '"1"', "1.0", '2,"turn":1', '1,"verdict":"fail"'])
def test_ambiguous_judge_json_cannot_count_as_a_pass(turn: str) -> None:
    message = '{"verdict":"pass","reason":"ok","turns":[{"turn":' + turn + ',"verdict":"pass","reason":"ok"}]}'
    with pytest.raises(ValueError, match="verdict schema"):
        parse_judge_reply({"assistant_message": message}, turn_count=1)


def test_missing_evidence_is_unscored_and_cannot_be_hidden_in_an_overall_grade():
    reply = {
        "verdict": "insufficient_evidence",
        "reason": "Original content unavailable",
        "turns": [{"turn": 1, "verdict": "insufficient_evidence", "reason": "Only the revision is visible"}],
    }
    with pytest.raises(InsufficientJudgeEvidence, match="Original content"):
        parse_judge_reply({"assistant_message": json.dumps(reply)}, turn_count=1)
    for grade in ("pass", "fail"):
        reply["verdict"] = grade
        with pytest.raises(ValueError, match="verdict schema"):
            parse_judge_reply({"assistant_message": json.dumps(reply)}, turn_count=1)


def test_trial_rule_changes_only_grading_instructions_and_counts_toward_capacity() -> None:
    """A trial must receive the same blinded evidence and leave the next ordinary score alone."""
    turn = JudgeTurn(
        turn=1,
        question="What is the probability?",
        expected_answer="37.5%",
        candidate_answer="38.75%. So the probability is 37.5%.",
    )

    def render(**overrides):
        return build_judge_message(
            context={"candidate_model": "hidden-model"},
            turns=[turn],
            trace={"events": [], "artifacts": []},
            **overrides,
        )

    original = render(max_chars=20_000)
    rule = "Fail conflicting conclusions."
    instructions = JUDGE_INSTRUCTIONS + "\n" + rule
    trial = render(instructions=instructions, max_chars=20_000)
    assert rule in trial and "hidden-model" not in trial
    assert _sections(trial) == _sections(original)
    with pytest.raises(InsufficientJudgeEvidence):
        render(instructions=instructions, max_chars=len(original))
    assert render(max_chars=len(original)) == original


@pytest.mark.parametrize(
    ("decision", "reference", "score"),
    [("fail", "fail", "pass"), ("fail", "pass", "fail"), ("pass", "fail", "fail"), ("pass", "pass", "pass")],
)
def test_agreement_scores_the_review_not_the_candidate_pass_rate(decision, reference, score):
    from agentflow_core.app.endpoints.eval_calibration import score_reviewed_verdict

    answer = json.dumps(
        {
            "verdict": decision,
            "reason": "Checked the answer.",
            "turns": [{"turn": 1, "verdict": decision, "reason": "Checked the answer."}],
        }
    )
    result = score_reviewed_verdict("judge", answer, reference, 1)
    assert result.status == "completed" and result.verdict["verdict"] == score
    assert result.conversation_id is None and result.turn_verdicts[0]["verdict"] == score
    incomplete = score_reviewed_verdict("judge", answer, reference, 2)
    assert incomplete.status == "failed" and incomplete.verdict is None


def test_holdout_metadata_survives_roundtrip_without_accepting_partial_provenance():
    from agentflow_core.evals.datasets import EvaluationQuestionInput

    turn = {
        "question": "Recorded message",
        "expected_answer": "pass",
        "reviewed_turn_count": 1,
        "reviewer_type": "programmatic",
        "review_split": "holdout",
    }
    saved = EvaluationQuestionInput.model_validate({"turns": [turn]})
    assert saved.model_dump()["turns"][0].items() >= turn.items()
    for key in ("reviewed_turn_count", "reviewer_type", "review_split"):
        with pytest.raises(ValueError):
            EvaluationQuestionInput.model_validate({"turns": [{k: v for k, v in turn.items() if k != key}]})


def test_judge_pairs_use_matching_trials_and_exclude_missing_verdicts():
    from types import SimpleNamespace

    from agentflow_core.app.endpoints.eval_report_responses import compare_verdicts, matched_results

    def attempt(key, agreement):
        judges = (
            []
            if agreement is None
            else [
                SimpleNamespace(
                    attempt_number=1,
                    status="completed",
                    verdict={"method": "verdict_match", "verdict": "pass" if agreement else "fail"},
                )
            ]
        )
        return SimpleNamespace(question_id=key, status="completed", judge_attempts=judges)

    questions = [
        SimpleNamespace(id=i, position=i, turns=[{"reviewed_turn_count": 1, "expected_answer": ref}])
        for i, ref in enumerate(["fail", "fail", "pass", "pass"])
    ]
    run = SimpleNamespace(questions=questions, trials_per_question=2)
    attempts = {
        0: [attempt(0, True), attempt(1, False), attempt(2, True), attempt(3, False)],
        1: [attempt(3, None), attempt(2, False), attempt(1, True), attempt(0, False)],
    }
    shared = matched_results(run, attempts)
    assert [(m.scored, m.passed, m.excluded, m.false_passes, m.false_failures) for m in shared.values()] == [
        (3, 2, 1, 1, 0),
        (3, 1, 1, 1, 1),
    ]
    counts = compare_verdicts(run, attempts)
    assert counts[1].model_dump() == {
        "false_passes": 1,
        "false_failures": 1,
        "paired": 3,
        "improved": 1,
        "regressed": 2,
        "repeated": 1,
        "inconsistent": 1,
    }
