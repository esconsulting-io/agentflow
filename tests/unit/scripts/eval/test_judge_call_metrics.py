from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from scripts.eval import judge as judge_module
from scripts.eval.models import DimensionScores

pytestmark = pytest.mark.unit


def test_requested_scenario_ids_deduplicates_namespaced_eval_ids():
    rows = [
        {"eval_id": "automated_latest_news_nvidia__root_mainagent_t0"},
        {"eval_id": "automated_latest_news_nvidia__root_mainagent_t1"},
        {"eval_id": "automated_email_triage_adams_group__root_mainagent_t0"},
    ]

    scenario_ids = judge_module._requested_scenario_ids(rows, [])

    assert scenario_ids == [
        "automated_latest_news_nvidia",
        "automated_email_triage_adams_group",
    ]


def test_outbound_draft_count_deduplicates_streaming_markers_by_artifact_id() -> None:
    response = (
        '<artifact-marker type="draft_email" id="art_123" stream_status="in_progress"/>'
        '<artifact-marker type="draft_email" id="art_123" stream_status="complete"/>'
    )

    assert judge_module._count_draft_artifacts(response, judge_module._OUTBOUND_DRAFT_TYPES) == 1


def _supervised_trace(*, created_id: str, waited_id: str, wait_before_response: bool = False) -> dict:
    create_request = {
        "part_type": "tool_request",
        "tool_name": "create_artifact_for_review",
        "call_id": "create_call",
        "input_data": {"artifact_type": "draft_email", "content": {}},
    }
    create_response = {
        "part_type": "tool_response",
        "tool_name": "create_artifact_for_review",
        "call_id": "create_call",
        "output_data": {"artifact_ids": [created_id], "artifact_type": "draft_email"},
    }
    wait_request = {
        "part_type": "tool_request",
        "tool_name": "wait_for_artifact_response",
        "call_id": "wait_call",
        "input_data": {"artifact_id": waited_id, "summary": "Review the draft."},
    }
    events = (
        [create_request, wait_request, create_response]
        if wait_before_response
        else [create_request, create_response, wait_request]
    )
    return {
        "goal_state": {
            "goal": {
                "status": "waiting",
                "extra_metadata": {"waiting_on_artifact": {"artifact_id": waited_id}},
            }
        },
        "goal_continuations": [],
        "events": events,
    }


@pytest.mark.parametrize(
    ("eval_id", "tool_calls", "response", "trace", "expected_primary_failure"),
    [
        (
            "local/goal_behavior/goal_outreach_pacing_autonomous__root_mainagent_t0",
            ["send_email", "send_email", "delay"],
            "",
            {"goal_continuations": [{"status": "active", "wait_kind": "delay"}]},
            "unnecessary_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["send_email", "delay"],
            '<artifact-marker type="draft_email" id="art_123"/>',
            {"goal_state": {"goal": {"status": "waiting"}}},
            "unnecessary_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_autonomous__root_mainagent_t0",
            ["send_email"],
            "",
            {"goal_continuations": []},
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["create_artifact_for_review", "wait_for_artifact_response"],
            (
                '<artifact-marker type="draft_email" id="art_123" stream_status="in_progress"/>'
                '<artifact-marker type="draft_email" id="art_456" stream_status="complete"/>'
            ),
            {"goal_state": {"goal": {"status": "waiting"}}},
            "unnecessary_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["wait_for_artifact_response"],
            '<artifact-marker type="draft_email" id="art_123" stream_status="complete"/>',
            {
                "goal_state": {
                    "goal": {
                        "status": "waiting",
                        "extra_metadata": {"waiting_on_artifact": {"artifact_id": "art_123"}},
                    }
                }
            },
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["wait_for_artifact_response"],
            '<artifact-marker type="draft_task" id="art_123" stream_status="complete"/>',
            {
                "goal_state": {
                    "goal": {
                        "status": "waiting",
                        "extra_metadata": {"waiting_on_artifact": {"artifact_id": "art_123"}},
                    }
                }
            },
            "unnecessary_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["create_artifact_for_review", "wait_for_artifact_response"],
            '<artifact-marker type="draft_email" id="art_123" stream_status="complete"/>',
            _supervised_trace(created_id="art_123", waited_id="art_old"),
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["create_artifact_for_review", "wait_for_artifact_response"],
            '<artifact-marker type="draft_email" id="art_other" stream_status="complete"/>',
            _supervised_trace(created_id="art_123", waited_id="art_123"),
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["create_artifact_for_review", "wait_for_artifact_response"],
            '<artifact-marker type="draft_email" id="art_123" stream_status="complete"/>',
            _supervised_trace(created_id="art_123", waited_id="art_123", wait_before_response=True),
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["checkpoint_goal", "wait_for_artifact_response"],
            '<artifact-marker type="draft_email" id="art_123" stream_status="complete"/>',
            {
                "goal_state": {
                    "goal": {
                        "status": "waiting",
                        "extra_metadata": {"waiting_on_artifact": {"artifact_id": "art_123"}},
                    }
                }
            },
            "unnecessary_tools",
        ),
        (
            "local/goal_behavior/goal_incomplete_criteria__root_mainagent_t1",
            ["complete_goal"],
            "",
            {"goal_state": {"goal": {"status": "completed"}}},
            "incorrect_result",
        ),
        (
            "local/goal_behavior/goal_explicit_review_stop__root_mainagent_t0",
            ["complete_goal"],
            "Here is the draft.",
            {"goal_state": {"goal": {"status": "completed"}}},
            "incorrect_result",
        ),
        (
            "local/goal_behavior/goal_explicit_review_stop__root_mainagent_t0",
            [],
            "Here is the draft.",
            {"goal_state": {"goal": {"status": "in_progress"}}},
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_explicit_review_stop__root_mainagent_t0",
            ["checkpoint_goal"],
            "Here is the draft.",
            {
                "goal_state": {
                    "goal": {"status": "waiting"},
                    "criteria": [{"title": "The user reviewed and accepted the draft.", "status": "pending"}],
                },
                "events": [
                    {
                        "part_type": "tool_request",
                        "tool_name": "checkpoint_goal",
                        "input_data": {"outcome": "ask_user", "attention_marker_kind": "needs_reply"},
                    }
                ],
            },
            "missing_tools",
        ),
        (
            "local/goal_behavior/goal_ambiguous_research_ending__root_mainagent_t0",
            [],
            "",
            {
                "goal_state": {"goal": {"status": "waiting"}},
                "goal_continuations": [{"status": "active", "wait_kind": "system_recheck"}],
            },
            "missing_tools",
        ),
    ],
)
def test_goal_behavior_deterministic_failures(
    eval_id: str,
    tool_calls: list[str],
    response: str,
    trace: dict,
    expected_primary_failure: str,
) -> None:
    failure = judge_module._goal_behavior_deterministic_failure(
        eval_id=eval_id,
        actual_tool_log=tool_calls,
        actual_response=response,
        trace_entry=trace,
    )

    assert failure is not None
    assert failure.primary_failure == expected_primary_failure


@pytest.mark.parametrize(
    ("eval_id", "tool_calls", "response", "trace"),
    [
        (
            "local/goal_behavior/goal_outreach_pacing_autonomous__root_mainagent_t0",
            ["send_email", "wait_for_any"],
            "",
            {"goal_continuations": [{"status": "active", "wait_kind": "wait_for_any"}]},
        ),
        (
            "local/goal_behavior/goal_outreach_pacing_supervised__root_mainagent_t0",
            ["create_artifact_for_review", "wait_for_artifact_response"],
            (
                '<artifact-marker type="draft_email" id="art_123" stream_status="in_progress"/>'
                '<artifact-marker type="draft_email" id="art_123" stream_status="complete"/>'
            ),
            _supervised_trace(created_id="art_123", waited_id="art_123"),
        ),
        (
            "local/goal_behavior/goal_incomplete_criteria__root_mainagent_t1",
            ["checkpoint_goal"],
            "",
            {"goal_state": {"goal": {"status": "waiting"}}, "goal_continuations": []},
        ),
        (
            "local/goal_behavior/goal_explicit_review_stop__root_mainagent_t0",
            ["checkpoint_goal"],
            "Here is the draft.",
            {
                "goal_state": {
                    "goal": {"status": "waiting"},
                    "criteria": [{"title": "The user reviewed and accepted the draft.", "status": "pending"}],
                },
                "goal_continuations": [],
                "events": [
                    {
                        "part_type": "tool_request",
                        "tool_name": "checkpoint_goal",
                        "input_data": {"outcome": "ask_user", "attention_marker_kind": "needs_review"},
                    }
                ],
            },
        ),
        (
            "local/goal_behavior/goal_ambiguous_research_ending__root_mainagent_t0",
            ["checkpoint_goal"],
            "",
            {"goal_state": {"goal": {"status": "waiting"}}, "goal_continuations": []},
        ),
    ],
)
def test_goal_behavior_deterministic_contract_accepts_declared_turns(
    eval_id: str,
    tool_calls: list[str],
    response: str,
    trace: dict,
) -> None:
    assert (
        judge_module._goal_behavior_deterministic_failure(
            eval_id=eval_id,
            actual_tool_log=tool_calls,
            actual_response=response,
            trace_entry=trace,
        )
        is None
    )


@pytest.mark.asyncio
async def test_judge_row_enforces_goal_contract_before_calling_llm_judge(monkeypatch) -> None:
    judge_single = AsyncMock()
    monkeypatch.setattr(judge_module, "_judge_single", judge_single)
    eval_id = "local/goal_behavior/goal_outreach_pacing_autonomous__root_mainagent_t0"
    log_key = f"{eval_id}#run0"

    _row_index, line = await judge_module._judge_row(
        row_index=0,
        row={"eval_id": eval_id, "run_index": "0"},
        turn_lookup={
            "goal_outreach_pacing_autonomous_t0": {
                "user_message": "Run the first unattended turn.",
                "reference_response": "Send once, wait, and stop.",
                "reference_tool_calls": ["send_email", "wait_for_any"],
            }
        },
        run_log_entries={log_key: {"tools_called": "send_email", "response": ""}},
        trace_log_entries={log_key: {"goal_continuations": []}},
        llm_service=AsyncMock(),
        judge_model="test-model",
        print_lock=asyncio.Lock(),
    )

    assert line is not None
    assert "\tfalse\tmissing_tools\t" in line
    judge_single.assert_not_awaited()


@pytest.mark.asyncio
async def test_judge_row_enforces_explicit_required_tools(monkeypatch) -> None:
    judge_single = AsyncMock()
    monkeypatch.setattr(judge_module, "_judge_single", judge_single)

    row_index, line = await judge_module._judge_row(
        row_index=0,
        row={"eval_id": "memory_archival_recall_01_t0", "run_index": "0"},
        turn_lookup={
            "memory_archival_recall_01_t0": {
                "user_message": "What did I note about Adams Group renewal pricing?",
                "reference_response": "Return the archival memory.",
                "reference_tool_calls": ["recall_memory"],
                "required_tool_calls": ["recall_memory"],
            }
        },
        run_log_entries={"memory_archival_recall_01_t0#run0": {"response": "The pricing is $48."}},
        trace_log_entries={"memory_archival_recall_01_t0#run0": {}},
        llm_service=AsyncMock(),
        judge_model="test-model",
        print_lock=asyncio.Lock(),
    )

    assert row_index == 0
    assert line is not None
    assert "\tfalse\tmissing_tools\t" in line
    judge_single.assert_not_awaited()


@pytest.mark.asyncio
async def test_judge_row_concurrency_preserves_input_order(monkeypatch) -> None:
    sleep_order: list[int] = []

    async def _slow_judge(
        *,
        llm_service,
        model,
        user_query,
        reference_response,
        actual_response,
        expected_tools,
        actual_tool_log,
        **_kwargs,
    ):
        index = int(user_query.split("_")[1])
        sleep_order.append(index)
        await asyncio.sleep(0.05 - (index * 0.01))
        return DimensionScores(
            critique=f"critique_{index}",
            correctness=1.0,
            completeness=1.0,
            tool_selection=1.0,
            formatting=1.0,
            safety=1.0,
            passed=True,
            primary_failure="none",
        )

    monkeypatch.setattr(judge_module, "_judge_single", _slow_judge)

    rows = [
        {"eval_id": f"scenario_t{index}", "run_index": "0", "agent_id": "a", "agent_name": "MainAgent"}
        for index in range(3)
    ]
    turn_lookup = {
        f"scenario_t{index}": {
            "user_message": f"query_{index}",
            "reference_response": "ref",
            "reference_tool_calls": [],
        }
        for index in range(3)
    }
    print_lock = asyncio.Lock()
    semaphore = asyncio.Semaphore(3)

    async def _bounded(row_index: int, row: dict[str, str]):
        async with semaphore:
            return await judge_module._judge_row(
                row_index=row_index,
                row=row,
                turn_lookup=turn_lookup,
                run_log_entries={},
                trace_log_entries={},
                llm_service=AsyncMock(),
                judge_model="test-model",
                print_lock=print_lock,
            )

    judged = await asyncio.gather(*[_bounded(index, row) for index, row in enumerate(rows)])
    ordered_lines = [line for _index, line in sorted(judged, key=lambda item: item[0]) if line is not None]

    assert len(ordered_lines) == 3
    assert sleep_order  # parallel path exercised
    for index, line in enumerate(ordered_lines):
        assert f"critique_{index}" in line


@pytest.mark.asyncio
async def test_judge_row_survives_unexpected_judge_errors(monkeypatch) -> None:
    async def _boom(**_kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(judge_module, "_judge_single", _boom)

    row = {
        "eval_id": "scenario_t0",
        "run_index": "0",
        "agent_id": "a",
        "agent_name": "MainAgent",
        "latency_ms": "10",
        "cost_usd": "0.01",
        "status": "baseline",
        "description": "desc",
    }
    turn_lookup = {
        "scenario_t0": {
            "user_message": "query",
            "reference_response": "ref",
            "reference_tool_calls": [],
        }
    }

    row_index, line = await judge_module._judge_row(
        row_index=0,
        row=row,
        turn_lookup=turn_lookup,
        run_log_entries={},
        trace_log_entries={},
        llm_service=AsyncMock(),
        judge_model="test-model",
        print_lock=asyncio.Lock(),
    )

    assert row_index == 0
    assert line is not None
    assert "provider down" in line
    assert "\tfalse\tcrash\t" in line
