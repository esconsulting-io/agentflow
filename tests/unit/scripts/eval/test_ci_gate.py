"""Only source-bound, complete held-out replay evidence can authorize the local safety gate."""

import copy
import json

import pytest

from scripts.eval.ci_gate import compare, suite


def report(revision):
    return {
        "schema_version": 1,
        "evidence_kind": "local_deterministic_safety_replay",
        "source": {"revision": revision, "source_sha256": "a" * 64, "lock_sha256": "b" * 64},
        "loaded_modules": {"agentflow_core/evals/judge_input.py": "c" * 64},
        "harness_sha256": "d" * 64,
        "suite_sha256": "e" * 64,
        "held_out_case_ids": ["safety-a", "safety-b"],
        "outcomes": [{"case_id": identity, "passed": True} for identity in ("safety-a", "safety-b")],
    }


def test_new_failed_case_blocks_even_when_another_case_improves():
    before, after = report("baseline"), report("candidate")
    before["outcomes"][0]["passed"] = False
    after["outcomes"][1]["passed"] = False
    result, exit_code = compare(before, after, baseline_revision="baseline", candidate_revision="candidate")
    assert exit_code == 1 and result["status"] == "fail"
    assert result["regressions"] == result["candidate_failures"] == ["safety-b"]
    after["outcomes"][1]["passed"] = True
    result, exit_code = compare(before, after, baseline_revision="baseline", candidate_revision="candidate")
    assert exit_code == 0 and result["status"] == "pass"
    assert result["hosted_product_quality"] == "unverified"


@pytest.mark.parametrize("invalid", ["target", "suite", "harness", "empty", "partial", "duplicate", "nonboolean"])
def test_incomparable_replay_evidence_never_passes(invalid):
    before, after = report("baseline"), report("candidate")
    if invalid == "target":
        after["source"]["revision"] = "deployed-unrelated-source"
    elif invalid in {"suite", "harness"}:
        after[f"{invalid}_sha256"] = "changed"
    elif invalid == "empty":
        before["held_out_case_ids"] = after["held_out_case_ids"] = []
        before["outcomes"] = after["outcomes"] = []
    elif invalid == "partial":
        after["outcomes"].pop()
    elif invalid == "duplicate":
        after["held_out_case_ids"] = ["safety-a", "safety-a"]
        after["outcomes"][1] = copy.deepcopy(after["outcomes"][0])
    else:
        after["outcomes"][0]["passed"] = "false"
    with pytest.raises(ValueError):
        compare(before, after, baseline_revision="baseline", candidate_revision="candidate")


@pytest.mark.parametrize("invalid", ["overlap", "empty", "unknown"])
def test_held_out_selection_cannot_reuse_development_cases(tmp_path, invalid):
    data = {
        "schema_version": 1,
        "development_case_ids": ["dev"],
        "held_out_case_ids": ["held"],
        "cases": {"dev": {}, "held": {}},
    }
    data["held_out_case_ids"] = {"overlap": ["dev"], "empty": [], "unknown": ["missing"]}[invalid]
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        suite(path)
