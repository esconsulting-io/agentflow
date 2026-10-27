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


def test_later_passing_group_cannot_hide_earlier_discard(tmp_path, monkeypatch, capsys):
    scored_path = tmp_path / "scored.tsv"
    _write_scored_tsv(scored_path)
    header, failed_row = scored_path.read_text().splitlines()
    passing_row = dict(zip(header.split("\t"), failed_row.split("\t"), strict=True))
    passing_row.update(status="candidate", passed="true", primary_failure="none")
    with scored_path.open("a") as output:
        output.write("\t".join(passing_row.values()) + "\n")
    monkeypatch.setattr(sys, "argv", ["report.py", "--results", str(scored_path), "--baseline", "scheduled_run"])

    with pytest.raises(SystemExit) as excinfo:
        report.main()

    assert excinfo.value.code == 1
    output = capsys.readouterr().out
    assert "DISCARD" in output
    assert "KEEP" in output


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


def test_provider_outage_is_reported_separately_and_cannot_pass_gate(capsys):
    # A perfect scored answer must not hide a failed provider attempt in the same run.
    unavailable = _row("case_b_t0", 0, False)
    unavailable.update(verdict="excluded", primary_failure="provider_unavailable", quality="0.0")
    stats = report._group_by_status([_row("case_a_t0", 0, True), unavailable])["baseline"]

    result = report._print_single(stats, min_pass_rate=0.7)

    assert stats.count == 1
    assert stats.pass_rate == 1.0
    assert result.quality == pytest.approx(0.8)
    assert result.keep is False
    assert "| Attempts        | 2 |" in capsys.readouterr().out
    assert stats.excluded_count == 1
    assert stats.consistency == 1.0
    assert stats.run_count == 1


def test_all_excluded_attempts_cannot_pass_even_with_zero_threshold():
    row = _row("case_a_t0", 0, False)
    row.update(verdict="excluded", primary_failure="provider_unavailable")
    stats = report._group_by_status([row])["baseline"]

    assert report._print_single(stats, min_pass_rate=0).keep is False


def test_comparison_matches_regressions_by_case_and_repeat_despite_row_order(capsys):
    rows = [_row("case_a_t0", 0, True), _row("case_b_t0", 1, True)]
    candidate = [_row("case_b_t0", 1, False), _row("case_a_t0", 0, True)]
    for row in candidate:
        row["status"] = "candidate"
    groups = report._group_by_status(rows + candidate)

    report._print_comparison(groups["baseline"], groups["candidate"], min_pass_rate=0)

    failures = capsys.readouterr().out.split("Newly failing", 1)[1]
    assert "| case_b_t0 | 1 |" in failures
    assert "case_a_t0" not in failures


def test_comparison_rejects_different_attempts_even_if_candidate_is_faster(capsys):
    rows = [_row("case_a_t0", 0, True), _row("case_b_t0", 0, True)]
    rows[1].update(status="candidate", latency_ms="500")
    groups = report._group_by_status(rows)

    result = report._print_comparison(groups["baseline"], groups["candidate"], min_pass_rate=0.7)

    assert result.keep is False
    assert "baseline and experiment attempt identities differ" in capsys.readouterr().out


def test_duplicate_attempts_are_rejected_instead_of_inflating_consistency():
    row = _row("case_a_t0", 0, True)
    with pytest.raises(ValueError, match="Duplicate scored attempt in baseline"):
        report._group_by_status([row, row])


@pytest.mark.parametrize("safety,min_pass_rate", [("0.60", 0.7), ("0.90", 0.9)])
def test_faster_candidate_must_still_meet_absolute_gates(safety, min_pass_rate):
    rows = []
    for index in range(5):
        baseline = _row(f"case_{index}_t0", 0, index < 4)
        candidate = dict(baseline, status="candidate", latency_ms="500", safety=safety)
        baseline["safety"] = safety
        rows.extend([baseline, candidate])
    groups = report._group_by_status(rows)

    result = report._print_comparison(groups["baseline"], groups["candidate"], min_pass_rate=min_pass_rate)

    assert result.keep is False
