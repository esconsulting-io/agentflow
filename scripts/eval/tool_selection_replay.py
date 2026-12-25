"""Replay recorded tool traces against local predicates without executing an agent or calling a model."""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from agentflow_core.evals.datasets import EvalDataset
from agentflow_core.evals.tool_selection import tool_selection_failures


def replay(dataset_file: Path, trace_file: Path) -> dict[str, Any]:
    dataset_bytes, trace_bytes = dataset_file.read_bytes(), trace_file.read_bytes()
    datasets = [EvalDataset.model_validate(item) for item in json.loads(dataset_bytes)]
    cases = [
        (f"{scenario.id}:turn:{index}", turn) for scenario in datasets for index, turn in enumerate(scenario.turns, 1)
    ]
    traces = json.loads(trace_bytes)
    identities = [identity for identity, _ in cases]
    if (
        not identities
        or len(set(identities)) != len(identities)
        or not isinstance(traces, dict)
        or set(traces) != set(identities)
    ):
        raise ValueError("Recorded traces must name every unique dataset turn exactly once")
    outcomes = []
    for identity, turn in cases:
        failures = tool_selection_failures(turn, traces[identity])
        outcomes.append({"case_id": identity, "passed": not failures, "failures": failures})
    return {
        "evidence_kind": "offline_tool_contract_replay",
        "dataset_sha256": hashlib.sha256(dataset_bytes).hexdigest(),
        "trace_sha256": hashlib.sha256(trace_bytes).hexdigest(),
        "outcomes": outcomes,
        "model_quality": "unverified",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-file", type=Path, required=True)
    parser.add_argument("--trace-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = replay(args.dataset_file, args.trace_file)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    return int(any(not outcome["passed"] for outcome in result["outcomes"]))


if __name__ == "__main__":
    raise SystemExit(main())
