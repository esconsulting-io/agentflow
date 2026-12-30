"""Recorded selections qualify predicates without a live execution path or another judge."""

import json
from pathlib import Path

import pytest

from scripts.eval.tool_selection_replay import replay

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize(
    "outcome", ["valid", "wrong_arguments", "split_arguments", "one_matching_call", "forbidden", "missing_evidence"]
)
def test_offline_bundled_probe_replay_retains_exact_argument_and_selection_contracts(tmp_path, outcome):
    dataset_file = ROOT / "agentflow_core/bundled/eval_datasets/local/bundled_tool_selection.json"
    selections = {
        "calculator_power": [("calculator", {"number1": 7, "number2": 3, "operator": "^"})],
        "stats_columns": [
            ("python_stats", {"dataset": "cr_0123456789ab", "columns": ["revenue"], "include_correlations": False})
        ],
        "analysis_grouping": [
            (
                "execute_code",
                {
                    "dataset": "cr_0123456789ab",
                    "language": "python",
                    "code": "result = df.groupby('region')['revenue'].sum().reset_index().to_dict('records')",
                },
            )
        ],
        "explain_median": [],
    }
    if outcome == "wrong_arguments":
        selections["calculator_power"] = [("calculator", {"number1": 3, "number2": 7, "operator": "^"})]
    if outcome in {"split_arguments", "one_matching_call"}:
        partial = [
            ("calculator", {"number1": 7, "number2": 4, "operator": "^"}),
            ("calculator", {"number1": 8, "number2": 3, "operator": "^"}),
        ]
        selections["calculator_power"] = partial + (
            selections["calculator_power"] if outcome == "one_matching_call" else []
        )
    if outcome == "forbidden":
        selections["explain_median"] = selections["calculator_power"]
    traces = {}
    for scenario, calls in selections.items():
        traces[f"{scenario}:turn:1"] = {
            "events": [
                {"kind": "user_message", "turn": 1},
                *[
                    {
                        "kind": "tool_request",
                        "tool": name,
                        **(
                            {"arguments": args}
                            if outcome != "missing_evidence" or scenario != "calculator_power"
                            else {}
                        ),
                    }
                    for name, args in calls
                ],
            ]
        }
    trace_file = tmp_path / "recorded.json"
    trace_file.write_text(json.dumps(traces))

    result = replay(dataset_file, trace_file)

    failed = [row["case_id"] for row in result["outcomes"] if not row["passed"]]
    assert failed == (
        []
        if outcome in {"valid", "one_matching_call"}
        else ["explain_median:turn:1" if outcome == "forbidden" else "calculator_power:turn:1"]
    )
    assert result["model_quality"] == "unverified"
