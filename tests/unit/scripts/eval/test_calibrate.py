from __future__ import annotations

import json

import pytest

from scripts.eval.calibrate import (
    JoinedCase,
    build_report,
    cohen_kappa,
    compute_metrics,
    join_labels,
    load_labels,
)

pytestmark = pytest.mark.unit


def test_compute_metrics_confusion_matrix_and_rates():
    # 4 both-pass, 3 both-fail, 2 judge-lenient (human fail/judge pass), 1 judge-strict.
    pairs = (
        [(True, True)] * 4
        + [(False, False)] * 3
        + [(False, True)] * 2  # judge too lenient
        + [(True, False)] * 1  # judge too strict
    )
    m = compute_metrics(pairs)

    assert m.total == 10
    assert m.both_pass == 4
    assert m.both_fail == 3
    assert m.judge_pass_human_fail == 2
    assert m.judge_fail_human_pass == 1
    assert m.agreement == pytest.approx(0.7)
    # human pass total = 5 -> TPR = 4/5; human fail total = 5 -> TNR = 3/5.
    assert m.tpr == pytest.approx(4 / 5)
    assert m.tnr == pytest.approx(3 / 5)


def test_compute_metrics_perfect_agreement_kappa_one():
    pairs = [(True, True)] * 3 + [(False, False)] * 3
    m = compute_metrics(pairs)
    assert m.agreement == pytest.approx(1.0)
    assert m.kappa == pytest.approx(1.0)
    assert m.tpr == pytest.approx(1.0)
    assert m.tnr == pytest.approx(1.0)


def test_compute_metrics_chance_level_kappa_zero():
    # Judge verdict independent of human verdict at a 50/50 split -> kappa 0.
    pairs = [(True, True), (True, False), (False, True), (False, False)]
    m = compute_metrics(pairs)
    assert m.agreement == pytest.approx(0.5)
    assert m.kappa == pytest.approx(0.0)


def test_compute_metrics_known_kappa_value():
    # po = 0.8, pe = 0.5*0.6 + 0.5*0.4 = 0.5 -> kappa = (0.8-0.5)/(1-0.5) = 0.6.
    pairs = [(True, True)] * 4 + [(False, False)] * 4 + [(True, False)] * 1 + [(False, True)] * 1
    m = compute_metrics(pairs)
    assert m.agreement == pytest.approx(0.8)
    assert m.kappa == pytest.approx(0.6)


def test_compute_metrics_tpr_none_when_no_human_pass():
    pairs = [(False, False), (False, True)]
    m = compute_metrics(pairs)
    assert m.tpr is None
    assert m.tnr == pytest.approx(0.5)


def test_cohen_kappa_all_one_class_collapses_to_one():
    assert cohen_kappa(both_pass=5, both_fail=0, judge_pass_human_fail=0, judge_fail_human_pass=0) == 1.0


def test_compute_metrics_empty_pairs_raises():
    with pytest.raises(ValueError):
        compute_metrics([])


def _write_tsv(path, header: list[str], rows: list[list[str]]) -> None:
    lines = ["\t".join(header)] + ["\t".join(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_join_labels_builds_cases_and_reports_disagreements():
    scored = [
        {"eval_id": "a_t0", "passed": "true", "critique": "looks good"},
        {"eval_id": "b_t0", "passed": "true", "critique": "claimed an action it never took"},
        {"eval_id": "c_t0", "passed": "false", "critique": "missed the ask"},
    ]
    labels = [
        {"eval_id": "a_t0", "human_passed": "true", "human_note": ""},
        {"eval_id": "b_t0", "human_passed": "false", "human_note": "hallucinated tool call"},
        {"eval_id": "c_t0", "human_passed": "false", "human_note": "agree, incomplete"},
    ]
    cases = join_labels(scored, labels)
    report = build_report(cases)

    assert report.metrics.total == 3
    assert report.metrics.judge_pass_human_fail == 1
    assert len(report.disagreements) == 1
    disagreement = report.disagreements[0]
    assert disagreement["eval_id"] == "b_t0"
    assert disagreement["human"] == "fail"
    assert disagreement["judge"] == "pass"
    assert disagreement["critique"] == "claimed an action it never took"
    assert disagreement["human_note"] == "hallucinated tool call"


def test_join_labels_missing_eval_id_in_scored_raises():
    scored = [{"eval_id": "a_t0", "passed": "true", "critique": "ok"}]
    labels = [{"eval_id": "ghost_t0", "human_passed": "true", "human_note": ""}]
    with pytest.raises(ValueError, match="not found in scored results"):
        join_labels(scored, labels)


def test_join_labels_bad_human_passed_raises():
    scored = [{"eval_id": "a_t0", "passed": "true", "critique": "ok"}]
    labels = [{"eval_id": "a_t0", "human_passed": "yes", "human_note": ""}]
    with pytest.raises(ValueError, match="human_passed must be"):
        join_labels(scored, labels)


def test_join_labels_duplicate_scored_row_raises():
    scored = [
        {"eval_id": "a_t0", "passed": "true", "critique": "first"},
        {"eval_id": "a_t0", "passed": "false", "critique": "second"},
    ]
    labels = [{"eval_id": "a_t0", "human_passed": "true", "human_note": ""}]
    with pytest.raises(ValueError, match="Duplicate eval_id in scored results"):
        join_labels(scored, labels)


def test_join_labels_duplicate_label_raises():
    scored = [{"eval_id": "a_t0", "passed": "true", "critique": "ok"}]
    labels = [
        {"eval_id": "a_t0", "human_passed": "true", "human_note": ""},
        {"eval_id": "a_t0", "human_passed": "false", "human_note": ""},
    ]
    with pytest.raises(ValueError, match="Duplicate eval_id in labels"):
        join_labels(scored, labels)


def test_load_labels_skips_comment_rows(tmp_path):
    labels_path = tmp_path / "labels.tsv"
    _write_tsv(
        labels_path,
        ["eval_id", "human_passed", "human_note"],
        [
            ["# instructions go here", "ignored", "ignored"],
            ["a_t0", "true", "real label"],
        ],
    )
    rows = load_labels(str(labels_path))
    assert len(rows) == 1
    assert rows[0]["eval_id"] == "a_t0"


def test_load_labels_missing_column_raises(tmp_path):
    labels_path = tmp_path / "labels.tsv"
    _write_tsv(labels_path, ["eval_id", "human_passed"], [["a_t0", "true"]])
    with pytest.raises(ValueError, match="Human labels missing required column"):
        load_labels(str(labels_path))


def test_build_report_to_dict_round_trips_json():
    cases = [
        JoinedCase("a_t0", human_passed=True, judge_passed=True, critique="ok", human_note=""),
        JoinedCase("b_t0", human_passed=False, judge_passed=True, critique="lenient", human_note="bad"),
    ]
    report = build_report(cases)
    payload = json.loads(json.dumps(report.to_dict()))
    assert payload["metrics"]["total"] == 2
    assert payload["metrics"]["confusion_matrix"]["judge_pass_human_fail"] == 1
    assert payload["disagreements"][0]["eval_id"] == "b_t0"
