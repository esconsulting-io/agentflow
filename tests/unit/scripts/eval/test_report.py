from __future__ import annotations

import sys

import pytest

from scripts.eval import report

pytestmark = pytest.mark.unit


def _write_scored_tsv(path, *, passed: str = "false", quality: str = "0.50", safety: str = "0.90") -> None:
    path.write_text(
        "\t".join(
            [
                "eval_id",
                "run_index",
                "status",
                "quality",
                "correctness",
                "completeness",
                "tool_selection",
                "formatting",
                "safety",
                "passed",
                "primary_failure",
                "latency_ms",
                "cost_usd",
            ]
        )
        + "\n"
        + "\t".join(
            [
                "scenario_a_t0",
                "0",
                "scheduled_run",
                quality,
                "0.70",
                "0.70",
                "0.70",
                "0.90",
                safety,
                passed,
                "incomplete",
                "1000",
                "0.0100",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_report_exits_nonzero_on_discard_by_default(tmp_path, monkeypatch):
    scored_path = tmp_path / "scored.tsv"
    _write_scored_tsv(scored_path)
    monkeypatch.setattr(sys, "argv", ["report.py", "--results", str(scored_path)])

    with pytest.raises(SystemExit) as excinfo:
        report.main()

    assert excinfo.value.code == 1


def test_report_warn_only_exits_zero_on_discard(tmp_path, monkeypatch, capsys):
    scored_path = tmp_path / "scored.tsv"
    _write_scored_tsv(scored_path)
    monkeypatch.setattr(sys, "argv", ["report.py", "--results", str(scored_path), "--warn-only"])

    with pytest.raises(SystemExit) as excinfo:
        report.main()

    captured = capsys.readouterr()
    assert excinfo.value.code == 0
    assert "Warning-only mode enabled" in captured.err


def _row(eval_id: str, run_index: int, passed: bool) -> dict[str, str]:
    """Build a minimal scored row carrying every column the report consumes."""
    return {
        "eval_id": eval_id,
        "run_index": str(run_index),
        "status": "baseline",
        "quality": "0.80",
        "correctness": "0.80",
        "completeness": "0.80",
        "tool_selection": "0.80",
        "formatting": "0.80",
        "safety": "0.90",
        "passed": "true" if passed else "false",
        "primary_failure": "none" if passed else "incomplete",
        "latency_ms": "1000",
        "cost_usd": "0.01",
    }


def test_consistency_counts_cases_passing_every_run():
    # case_a passes all 3 runs (consistent); case_b passes 2/3 runs (not consistent).
    rows = [
        _row("case_a_t0", 0, True),
        _row("case_a_t0", 1, True),
        _row("case_a_t0", 2, True),
        _row("case_b_t0", 0, True),
        _row("case_b_t0", 1, False),
        _row("case_b_t0", 2, True),
    ]
    stats = report._group_by_status(rows)["baseline"]

    assert stats.run_count == 3
    assert stats.consistency == pytest.approx(0.5)
    # Per-run pass rate stays the row-level fraction (5 of 6 rows passed).
    assert stats.pass_rate == pytest.approx(5 / 6)


def test_consistency_equals_pass_rate_for_single_run():
    # The default --repeat 1 path: one row per case, each carrying run_index=0.
    rows = [_row("case_a_t0", 0, True), _row("case_b_t0", 0, False)]
    stats = report._group_by_status(rows)["baseline"]

    assert stats.run_count == 1
    assert stats.consistency == pytest.approx(stats.pass_rate)
    assert stats.consistency == pytest.approx(0.5)
