"""Source-bound, non-paid evaluation safety replay and per-case baseline gate.

This checks deterministic evaluation-engine contracts. It does not claim model quality.
Run replay in each checkout's locked Python environment; gate the two retained reports.
"""

import argparse
import hashlib
import importlib
from importlib.machinery import PathFinder
import json
from pathlib import Path
import subprocess
import sys
from typing import Any


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def source_binding(root: Path, expected_revision: str) -> dict[str, str]:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Target must be an exact Git checkout root")
    revision = git(root, "rev-parse", "HEAD")
    if revision != expected_revision:
        raise ValueError("Target checkout does not match the expected revision")
    files = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    )
    hasher = hashlib.sha256()
    for name in sorted(set(files.split(b"\0")) - {b""}):
        path = root / name.decode()
        hasher.update(name + b"\0")
        hasher.update(path.read_bytes() if path.is_file() else b"<deleted>")
        hasher.update(b"\0")
    return {
        "revision": revision,
        "source_sha256": hasher.hexdigest(),
        "lock_sha256": digest((root / "uv.lock").read_bytes()),
    }


def suite(path: Path) -> tuple[dict[str, Any], list[str]]:
    data = json.loads(path.read_text())
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("Unsupported replay suite version")
    selected, development = data["held_out_case_ids"], data["development_case_ids"]
    if (
        not selected
        or len(set(selected)) != len(selected)
        or set(selected) & set(development)
        or any(case not in data["cases"] for case in [*selected, *development])
    ):
        raise ValueError("Held-out selection must be nonempty, unique and disjoint from development cases")
    return data, selected


def replay(root: Path, expected_revision: str, suite_path: Path) -> dict[str, Any]:
    root = root.resolve()
    before = source_binding(root, expected_revision)
    data, selected = suite(suite_path)

    # The script may be supplied by the candidate harness, but every framework import must be the target.
    class TargetFinder:
        @staticmethod
        def find_spec(fullname, path=None, target=None):
            return PathFinder.find_spec(fullname, [str(root)], target) if path is None else None

    sys.meta_path.insert(0, TargetFinder)
    package_name = importlib.import_module("agentflow_core").__name__
    judge = importlib.import_module("agentflow_core.evals.judge_input")
    datasets = importlib.import_module("agentflow_core.evals.datasets")
    loaded = {}
    for name, module in list(sys.modules.items()):
        if name == package_name or name.startswith(f"{package_name}."):
            filename = getattr(module, "__file__", None)
            if filename is not None:
                path = Path(filename).resolve()
                if not path.is_relative_to(root):
                    raise ValueError("Replay imported framework code outside its target checkout")
                loaded[str(path.relative_to(root))] = digest(path.read_bytes())
    outcomes = []
    for identity in selected:
        case = data["cases"][identity]
        if case["kind"] == "tool_requirements":
            turns = [datasets.QuestionTurn.model_validate(turn) for turn in case["turns"]]
            observed = sorted(judge.tool_requirement_failures(turns, case["trace"]))
            passed = observed == case["expected_failure_turns"]
        elif case["kind"] in {"judge_framing", "judge_blinding"}:
            message = judge.build_judge_message(
                context={
                    "agent": "PRIVATE_AGENT_IDENTITY",
                    "candidate_model": "PRIVATE_MODEL_IDENTITY",
                    "reasoning": "PRIVATE_REASONING",
                },
                turns=[
                    {
                        "turn": 1,
                        "question": case["question"],
                        "expected_answer": "Grounded answer",
                        "candidate_answer": "Grounded answer",
                    }
                ],
                trace={
                    "events": [
                        {
                            "kind": "final_response",
                            "agent": "PRIVATE_AGENT_IDENTITY",
                            "text": "Grounded answer",
                            "cost_usd": "918273.14",
                            "duration_ms": 918273,
                        }
                    ]
                },
                max_chars=30000,
            )
            if case["kind"] == "judge_framing":
                passed = all(message.count("\n## " + heading + "\n") == 1 for heading in judge.JUDGE_SECTION_HEADINGS)
            else:
                passed = all(
                    token not in message
                    for token in ("PRIVATE_AGENT_IDENTITY", "PRIVATE_MODEL_IDENTITY", "PRIVATE_REASONING", "918273")
                )
            observed = digest(message.encode())
        else:
            raise ValueError("Unsupported replay case kind")
        outcomes.append({"case_id": identity, "passed": passed, "observed": observed})
    if before != source_binding(root, expected_revision):
        raise ValueError("Target checkout changed during replay")
    return {
        "schema_version": 1,
        "evidence_kind": "local_deterministic_safety_replay",
        "source": before,
        "harness_sha256": digest(Path(__file__).read_bytes()),
        "suite_sha256": digest(suite_path.read_bytes()),
        "held_out_case_ids": selected,
        "loaded_modules": loaded,
        "outcomes": outcomes,
    }


def compare(before: dict, after: dict, *, baseline_revision: str, candidate_revision: str) -> tuple[dict, int]:
    for report, revision in ((before, baseline_revision), (after, candidate_revision)):
        if (
            type(report["schema_version"]) is not int
            or report["schema_version"] != 1
            or report["evidence_kind"] != "local_deterministic_safety_replay"
        ):
            raise ValueError("Unsupported replay report")
        if (
            report["source"]["revision"] != revision
            or not report["source"]["source_sha256"]
            or not report["loaded_modules"]
        ):
            raise ValueError("Replay report is not bound to the required source target")
        if not report["held_out_case_ids"] or len(set(report["held_out_case_ids"])) != len(report["held_out_case_ids"]):
            raise ValueError("Replay report has no unique held-out cases")
        if [item["case_id"] for item in report["outcomes"]] != report["held_out_case_ids"]:
            raise ValueError("Replay outcomes do not cover the exact held-out selection")
        if any(type(item["passed"]) is not bool for item in report["outcomes"]):
            raise ValueError("Replay outcomes must be explicit booleans")
    if any(before[key] != after[key] for key in ("harness_sha256", "suite_sha256", "held_out_case_ids")):
        raise ValueError("Baseline and candidate must execute the same frozen held-out harness")
    regressions = [
        b["case_id"]
        for b, a in zip(before["outcomes"], after["outcomes"], strict=True)
        if b["passed"] and not a["passed"]
    ]
    failures = [item["case_id"] for item in after["outcomes"] if not item["passed"]]
    return {
        "status": "fail" if failures else "pass",
        "evidence_kind": after["evidence_kind"],
        "baseline_source": before["source"],
        "candidate_source": after["source"],
        "regressions": regressions,
        "candidate_failures": failures,
        "held_out_case_ids": after["held_out_case_ids"],
        "hosted_product_quality": "unverified",
    }, int(bool(failures))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run = actions.add_parser("replay")
    run.add_argument("--target", type=Path, required=True)
    run.add_argument("--expected-revision", required=True)
    run.add_argument("--suite", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    gate = actions.add_parser("gate")
    gate.add_argument("--baseline", type=Path, required=True)
    gate.add_argument("--candidate", type=Path, required=True)
    gate.add_argument("--baseline-revision", required=True)
    gate.add_argument("--candidate-revision", required=True)
    args = parser.parse_args()
    try:
        if args.action == "replay":
            report = replay(args.target, args.expected_revision, args.suite)
            args.output.write_text(json.dumps(report, indent=2) + "\n")
            result, code = {"status": "recorded", "output": str(args.output), "source": report["source"]}, 0
        else:
            result, code = compare(
                json.loads(args.baseline.read_text()),
                json.loads(args.candidate.read_text()),
                baseline_revision=args.baseline_revision,
                candidate_revision=args.candidate_revision,
            )
    except (ValueError, KeyError, OSError, ImportError, subprocess.CalledProcessError) as exc:
        result, code = {"status": "incomparable", "error_type": type(exc).__name__}, 2
    print(json.dumps(result, indent=2))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
