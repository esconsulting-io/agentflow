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
