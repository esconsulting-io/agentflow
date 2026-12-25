"""The safety replay runs on pull requests only when its paths change, so those paths must cover what it calls."""

from fnmatch import fnmatch
import importlib
from pathlib import Path
import sys

import yaml

from scripts.eval import ci_gate

ROOT = Path(__file__).resolve().parents[3]


def test_pull_request_paths_cover_every_framework_function_the_replay_calls(monkeypatch):
    workflow = yaml.safe_load((ROOT / ".github/workflows/eval-regression.yml").read_text())
    # PyYAML reads the bare key `on` as True.
    paths = (workflow.get("on") or workflow[True])["pull_request"]["paths"]
    called: set[str] = set()

    def record(frame, event, _arg):
        filename = frame.f_code.co_filename
        if event == "call" and frame.f_code.co_name != "<module>" and filename.startswith(str(ROOT / "agentflow_core")):
            called.add(str(Path(filename).relative_to(ROOT)))

    monkeypatch.setattr(ci_gate, "source_binding", lambda _root, _revision: {})
    # Import first, so module-level code of everything the replay imports is not counted as exercised.
    importlib.import_module("agentflow_core.evals.judge_input")
    importlib.import_module("agentflow_core.evals.datasets")
    sys.setprofile(record)
    try:
        report = ci_gate.replay(ROOT, "unused", ROOT / "tests/fixtures/evals/ci_safety_replay.json")
    finally:
        sys.setprofile(None)

    assert all(outcome["passed"] for outcome in report["outcomes"])
    assert "agentflow_core/evals/judge_input.py" in called
    assert sorted(path for path in called if not any(fnmatch(path, pattern) for pattern in paths)) == []
    for own in ("scripts/eval/ci_gate.py", "tests/fixtures/evals/ci_safety_replay.json"):
        assert any(fnmatch(own, pattern) for pattern in paths)
