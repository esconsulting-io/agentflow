from __future__ import annotations

import sys

import pytest

from scripts.eval import report

pytestmark = pytest.mark.unit


def _write_scored_tsv(path, *, quality: str = "0.50", safety: str = "0.90") -> None:
    path.write_text(
        "\t".join(
            [
                "eval_id",
                "status",
                "quality",
                "correctness",
                "completeness",
                "tool_selection",
                "formatting",
                "safety",
                "tool_f1",
                "direct_tool_f1",
                "sub_agent_f1",
                "task_f1",
                "latency_ms",
                "cost_usd",
            ]
        )
        + "\n"
        + "\t".join(
            [
                "scenario_a_t0",
                "scheduled_run",
                quality,
                "0.70",
                "0.70",
                "0.70",
                "0.90",
                safety,
                "0.50",
                "0.50",
                "0.00",
                "1.00",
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
