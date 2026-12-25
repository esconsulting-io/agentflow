"""Pyright warning baseline: keyed by (file, rule, message) so ORG-1 splits do not fail the gate."""

from __future__ import annotations

from collections import Counter
import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_pyright_baseline.py"
_spec = importlib.util.spec_from_file_location("check_pyright_baseline", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_pyright_baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_pyright_baseline)


def _report(root: Path, *warnings: tuple[str, int, str, str]) -> dict:
    diagnostics = [
        {
            "file": str(root / path),
            "severity": "warning",
            "rule": rule,
            "message": message,
            "range": {"start": {"line": line - 1, "character": 0}},
        }
        for path, line, rule, message in warnings
    ]
    return {
        "generalDiagnostics": diagnostics,
        "summary": {"filesAnalyzed": 1, "errorCount": 0, "warningCount": len(diagnostics)},
    }


def _run(root: Path, report: dict, baseline: list[dict]) -> int:
    (root / "verification").mkdir(exist_ok=True)
    (root / "verification/pyright_warning_baseline.json").write_text(json.dumps(baseline))
    (root / "report.json").write_text(json.dumps(report))
    return check_pyright_baseline.main([str(root / "report.json"), "--root", str(root)])


_BASELINE = [{"path": "agentflow_core/x.py", "rule": "reportCallIssue", "message": "Argument missing", "count": 2}]


def test_warnings_moving_to_new_helpers_in_the_same_file_pass(tmp_path: Path) -> None:
    # The same two warnings, now on different lines inside newly extracted functions.
    report = _report(
        tmp_path,
        ("agentflow_core/x.py", 140, "reportCallIssue", "Argument missing"),
        ("agentflow_core/x.py", 310, "reportCallIssue", "Argument missing"),
    )
    assert _run(tmp_path, report, _BASELINE) == 0


@pytest.mark.parametrize(
    "extra",
    [
        ("agentflow_core/x.py", 5, "reportCallIssue", "Argument missing"),  # count rises
        ("agentflow_core/x.py", 5, "reportCallIssue", "Another message"),  # new message
        ("agentflow_core/y.py", 5, "reportCallIssue", "Argument missing"),  # moved to another file
    ],
)
def test_new_warnings_fail(tmp_path: Path, extra: tuple[str, int, str, str]) -> None:
    report = _report(
        tmp_path,
        ("agentflow_core/x.py", 1, "reportCallIssue", "Argument missing"),
        ("agentflow_core/x.py", 2, "reportCallIssue", "Argument missing"),
        extra,
    )
    assert _run(tmp_path, report, _BASELINE) == 1


def test_resolved_warnings_must_be_removed_from_the_baseline(tmp_path: Path) -> None:
    report = _report(tmp_path, ("agentflow_core/x.py", 1, "reportCallIssue", "Argument missing"))
    assert _run(tmp_path, report, _BASELINE) == 1


def test_baseline_entries_carry_only_the_key_fields(tmp_path: Path) -> None:
    legacy = [{**_BASELINE[0], "owner": "f"}]
    with pytest.raises(ValueError, match="exactly path, rule, message and count"):
        _run(tmp_path, _report(tmp_path), legacy)


def test_write_baseline_round_trips(tmp_path: Path) -> None:
    report = _report(
        tmp_path,
        ("agentflow_core/x.py", 1, "reportCallIssue", "Argument missing"),
        ("agentflow_core/x.py", 9, "reportCallIssue", "Argument missing"),
    )
    (tmp_path / "verification").mkdir()
    (tmp_path / "report.json").write_text(json.dumps(report))
    assert (
        check_pyright_baseline.main([str(tmp_path / "report.json"), "--root", str(tmp_path), "--write-baseline"]) == 0
    )
    written = check_pyright_baseline.load_baseline(tmp_path / "verification/pyright_warning_baseline.json")
    assert written == Counter({check_pyright_baseline._key(_BASELINE[0]): 2})


def _write_baseline(root: Path, report: dict, baseline: list[dict]) -> int:
    (root / "verification").mkdir(exist_ok=True)
    (root / "verification/pyright_warning_baseline.json").write_text(json.dumps(baseline))
    (root / "report.json").write_text(json.dumps(report))
    return check_pyright_baseline.main([str(root / "report.json"), "--root", str(root), "--write-baseline"])


def test_write_baseline_refuses_to_record_a_new_warning(tmp_path: Path) -> None:
    report = _report(
        tmp_path,
        ("agentflow_core/x.py", 1, "reportCallIssue", "Argument missing"),
        ("agentflow_core/x.py", 2, "reportCallIssue", "Argument missing"),
        ("agentflow_core/y.py", 3, "reportCallIssue", "Argument missing"),
    )
    assert _write_baseline(tmp_path, report, _BASELINE) == 1
    written = check_pyright_baseline.load_baseline(tmp_path / "verification/pyright_warning_baseline.json")
    assert written == Counter({check_pyright_baseline._key(_BASELINE[0]): 2})


def test_write_baseline_records_a_resolved_warning(tmp_path: Path) -> None:
    report = _report(tmp_path, ("agentflow_core/x.py", 1, "reportCallIssue", "Argument missing"))
    assert _write_baseline(tmp_path, report, _BASELINE) == 0
    written = check_pyright_baseline.load_baseline(tmp_path / "verification/pyright_warning_baseline.json")
    assert written == Counter({check_pyright_baseline._key(_BASELINE[0]): 1})


def test_an_empty_baseline_blocks_every_warning(tmp_path: Path) -> None:
    report = _report(tmp_path, ("agentflow_core/x.py", 1, "reportCallIssue", "Argument missing"))
    assert _run(tmp_path, _report(tmp_path), []) == 0
    assert _run(tmp_path, report, []) == 1
    assert _write_baseline(tmp_path, report, []) == 1
