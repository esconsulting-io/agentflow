from __future__ import annotations

from typing import Any

import pytest

from scripts.eval import fetch_dataset as fetch_module

pytestmark = pytest.mark.unit


def test_parse_tool_calls_accepts_json_string():
    parsed = fetch_module._parse_tool_calls('["RecordsAgent","search_records"]')
    assert parsed == ["RecordsAgent", "search_records"]


def test_parse_tool_calls_rejects_non_json_string():
    parsed = fetch_module._parse_tool_calls("RecordsAgent,search_records")
    assert parsed == []


def test_normalize_scenario_shapes_turn_fields():
    scenario = {
        "id": "eval_records_lookup",
        "source_conversation_id": "conv_123",
        "agent": "MainAgent",
        "turns": [
            {
                "user_message": "Find Acme account",
                "reference_response": "Found it.",
                "reference_tool_calls": '["RecordsAgent","search_records"]',
                "reference_cost": "0.0012",
                "reference_latency_ms": "312",
                "reference_model": "openai/gpt-5.4",
            }
        ],
    }

    normalized = fetch_module._normalize_scenario(scenario)
    assert normalized["id"] == "eval_records_lookup"
    assert normalized["agent"] == "MainAgent"
    assert normalized["turns"] == [
        {
            "user_message": "Find Acme account",
            "reference_response": "Found it.",
            "reference_tool_calls": ["RecordsAgent", "search_records"],
            "reference_sub_agent_calls": [],
            "reference_direct_tool_calls": [],
            "reference_task_calls": [],
            "reference_cost": 0.0012,
            "reference_latency_ms": 312.0,
            "reference_model": "openai/gpt-5.4",
        }
    ]


def test_fetch_dataset_filters_single_scenario(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict[str, str] | None]] = []

    def fake_fetch_json(
        _client: Any,
        _api_base: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> Any:
        calls.append((path, params))
        if path == "/scenarios" and params == {"dataset_id": "automated_evals"}:
            return [{"id": "scenario_one"}, {"id": "scenario_two"}]
        if path == "/scenarios" and params == {"id": "scenario_two"}:
            return {
                "id": "scenario_two",
                "source_conversation_id": "conv_2",
                "agent": "MainAgent",
                "turns": [{"user_message": "u", "reference_response": "r"}],
            }
        raise AssertionError(f"Unexpected fetch call: path={path!r} params={params!r}")

    monkeypatch.setattr(fetch_module, "_fetch_json", fake_fetch_json)

    result = fetch_module.fetch_dataset(
        dataset_id="automated_evals",
        api_base="https://example.com/api",
        scenario_id="scenario_two",
    )

    assert [scenario["id"] for scenario in result] == ["scenario_two"]
    assert calls == [
        ("/scenarios", {"dataset_id": "automated_evals"}),
        ("/scenarios", {"id": "scenario_two"}),
    ]


def test_fetch_dataset_rejects_unknown_scenario(monkeypatch: pytest.MonkeyPatch):
    def fake_fetch_json(
        _client: Any,
        _api_base: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> Any:
        if path == "/scenarios" and params == {"dataset_id": "automated_evals"}:
            return [{"id": "scenario_one"}]
        raise AssertionError(f"Unexpected fetch call: path={path!r} params={params!r}")

    monkeypatch.setattr(fetch_module, "_fetch_json", fake_fetch_json)

    with pytest.raises(ValueError, match="scenario_id='scenario_two' was not found"):
        fetch_module.fetch_dataset(
            dataset_id="automated_evals",
            api_base="https://example.com/api",
            scenario_id="scenario_two",
        )
