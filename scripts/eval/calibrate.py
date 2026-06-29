"""Calibrate the LLM judge against human pass/fail labels.

A judge nobody validated against human labels is just vibes at scale. This
harness measures how well the judge's binary ``passed`` verdict agrees with a
human's ground-truth labels, so the judge prompt can be iterated until agreement
is high. A rule of thumb is >90% judge–human agreement (with a healthy Cohen's
kappa) before trusting the judge to gate experiments unattended. This tool only
reports the alignment — the human decides when it is good enough; there is no
invented pass/fail gate.

The human label is treated as ground truth. The most dangerous error is the
judge passing a turn the human failed (the judge is too lenient); the
disagreement list surfaces every mismatch with both critiques so the judge
prompt can be sharpened against real cases.

Usage:
    uv run python -m scripts.eval.calibrate \
        --scored scored_results.tsv \
        --labels calibration_labels.tsv \
        --output calibration_report.json
"""

import argparse
from dataclasses import dataclass, field
import json

from scripts.eval.utils import parse_passed, parse_scored_tsv, require_columns

AGREEMENT_TARGET = 0.90

LABEL_REQUIRED_COLUMNS = ("eval_id", "human_passed", "human_note")
SCORED_CALIBRATION_COLUMNS = ("eval_id", "passed", "critique")


@dataclass
class CalibrationMetrics:
    """Agreement metrics over (human, judge) verdict pairs. Human is ground truth."""

    total: int = 0
    both_pass: int = 0
    both_fail: int = 0
    judge_pass_human_fail: int = 0
    judge_fail_human_pass: int = 0
    agreement: float = 0.0
    tpr: float | None = None
    tnr: float | None = None
    kappa: float = 0.0

    def to_dict(self) -> dict:
        return {
            "total": self.total,
            "confusion_matrix": {
                "both_pass": self.both_pass,
                "both_fail": self.both_fail,
                "judge_pass_human_fail": self.judge_pass_human_fail,
                "judge_fail_human_pass": self.judge_fail_human_pass,
            },
            "agreement": self.agreement,
            "tpr": self.tpr,
            "tnr": self.tnr,
            "kappa": self.kappa,
        }


@dataclass
class JoinedCase:
    """One eval_id with its human label and the judge's scored verdict."""

    eval_id: str
    human_passed: bool
    judge_passed: bool
    critique: str
    human_note: str


def cohen_kappa(
    both_pass: int,
    both_fail: int,
    judge_pass_human_fail: int,
    judge_fail_human_pass: int,
) -> float:
    """Chance-corrected agreement (Cohen's kappa) for a 2x2 confusion matrix.

    Pure arithmetic — no stats dependency. When both raters place every
    observation in a single class the expected agreement is 1.0, the
    ``(po - pe) / (1 - pe)`` formula divides by zero, and kappa is mathematically
    undefined. Returning 1.0 here is a convention (not a derivation): observed
    agreement is perfect, so there is no disagreement left for chance-correction
    to discount.
    """
    total = both_pass + both_fail + judge_pass_human_fail + judge_fail_human_pass
    if total == 0:
        raise ValueError("Cannot compute kappa over zero labeled cases.")

    observed_agreement = (both_pass + both_fail) / total

    human_pass_rate = (both_pass + judge_fail_human_pass) / total
    judge_pass_rate = (both_pass + judge_pass_human_fail) / total
    expected_agreement = human_pass_rate * judge_pass_rate + (1 - human_pass_rate) * (1 - judge_pass_rate)

    if expected_agreement >= 1.0:
        return 1.0
    return (observed_agreement - expected_agreement) / (1 - expected_agreement)


def compute_metrics(pairs: list[tuple[bool, bool]]) -> CalibrationMetrics:
    """Compute the confusion matrix and agreement metrics from (human, judge) pairs.

    Pure function: deterministic arithmetic over verdict pairs, the human verdict
    first. ``tpr``/``tnr`` are ``None`` when there are no human-pass / human-fail
    cases to condition on.
    """
    if not pairs:
        raise ValueError("Cannot compute calibration metrics over zero labeled cases.")

    both_pass = sum(1 for human, judge in pairs if human and judge)
    both_fail = sum(1 for human, judge in pairs if not human and not judge)
    judge_pass_human_fail = sum(1 for human, judge in pairs if not human and judge)
    judge_fail_human_pass = sum(1 for human, judge in pairs if human and not judge)
    total = len(pairs)

    human_pass_total = both_pass + judge_fail_human_pass
    human_fail_total = both_fail + judge_pass_human_fail

    return CalibrationMetrics(
        total=total,
        both_pass=both_pass,
        both_fail=both_fail,
        judge_pass_human_fail=judge_pass_human_fail,
        judge_fail_human_pass=judge_fail_human_pass,
        agreement=(both_pass + both_fail) / total,
        tpr=(both_pass / human_pass_total) if human_pass_total else None,
        tnr=(both_fail / human_fail_total) if human_fail_total else None,
        kappa=cohen_kappa(both_pass, both_fail, judge_pass_human_fail, judge_fail_human_pass),
    )


def _parse_human_passed(value: str) -> bool:
    """Parse a human ``human_passed`` cell, failing loud on anything but true/false."""
    normalized = value.strip().lower()
    if normalized not in ("true", "false"):
        raise ValueError(f"human_passed must be 'true' or 'false', got {value!r}")
    return parse_passed(value)


def load_labels(path: str) -> list[dict]:
    """Load the human label TSV, failing loud if required columns are absent.

    Rows whose eval_id starts with ``#`` are treated as comments (the template
    ships its instructions that way) and dropped. The header must be the first
    line so column detection stays correct.
    """
    rows = parse_scored_tsv(path)
    require_columns(rows, LABEL_REQUIRED_COLUMNS, source="Human labels")
    rows = [row for row in rows if not row["eval_id"].lstrip().startswith("#")]
    if not rows:
        raise ValueError(f"No human labels found in {path}")
    return rows


def join_labels(scored_rows: list[dict], label_rows: list[dict]) -> list[JoinedCase]:
    """Join human labels to scored rows on eval_id, treating the human label as ground truth."""
    require_columns(scored_rows, SCORED_CALIBRATION_COLUMNS)

    scored_by_id: dict[str, dict] = {}
    for row in scored_rows:
        eval_id = row["eval_id"]
        if eval_id in scored_by_id:
            raise ValueError(f"Duplicate eval_id in scored results: {eval_id}")
        scored_by_id[eval_id] = row

    cases: list[JoinedCase] = []
    seen: set[str] = set()
    for label in label_rows:
        eval_id = label["eval_id"].strip()
        if not eval_id:
            raise ValueError("Label row is missing an eval_id.")
        if eval_id in seen:
            raise ValueError(f"Duplicate eval_id in labels: {eval_id}")
        seen.add(eval_id)

        scored = scored_by_id.get(eval_id)
        if scored is None:
            raise ValueError(f"Labeled eval_id not found in scored results: {eval_id}")

        cases.append(
            JoinedCase(
                eval_id=eval_id,
                human_passed=_parse_human_passed(label["human_passed"]),
                judge_passed=parse_passed(scored["passed"]),
                critique=scored["critique"],
                human_note=label["human_note"].strip(),
            )
        )
    return cases


@dataclass
class CalibrationReport:
    metrics: CalibrationMetrics
    disagreements: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"metrics": self.metrics.to_dict(), "disagreements": self.disagreements}


def build_report(cases: list[JoinedCase]) -> CalibrationReport:
    """Compute metrics and the disagreement list from joined cases."""
    metrics = compute_metrics([(case.human_passed, case.judge_passed) for case in cases])
    disagreements = [
        {
            "eval_id": case.eval_id,
            "human": "pass" if case.human_passed else "fail",
            "judge": "pass" if case.judge_passed else "fail",
            "critique": case.critique,
            "human_note": case.human_note,
        }
        for case in cases
        if case.human_passed != case.judge_passed
    ]
    return CalibrationReport(metrics=metrics, disagreements=disagreements)


def _fmt_rate(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def render_markdown(report: CalibrationReport) -> str:
    """Render a human-readable markdown summary, ending in a single verdict line."""
    m = report.metrics
    lines = [
        f"## Judge calibration ({m.total} labeled cases)",
        "",
        "| Human \\ Judge | Judge pass | Judge fail |",
        "|---------------|------------|------------|",
        f"| Human pass    | {m.both_pass} | {m.judge_fail_human_pass} (too strict) |",
        f"| Human fail    | {m.judge_pass_human_fail} (too lenient) | {m.both_fail} |",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Agreement (accuracy) | {m.agreement:.0%} |",
        f"| TPR (judge pass \\| human pass) | {_fmt_rate(m.tpr)} |",
        f"| TNR (judge fail \\| human fail) | {_fmt_rate(m.tnr)} |",
        f"| Cohen's kappa | {m.kappa:.2f} |",
    ]

    if report.disagreements:
        lines += [
            "",
            "### Disagreements (judge ≠ human)",
            "",
            "| eval_id | human | judge | judge critique | human note |",
            "|---------|-------|-------|----------------|------------|",
        ]
        for d in report.disagreements:
            critique = d["critique"].replace("|", "\\|")
            note = d["human_note"].replace("|", "\\|")
            lines.append(f"| {d['eval_id']} | {d['human']} | {d['judge']} | {critique} | {note} |")

    target_clause = (
        f"meets the {AGREEMENT_TARGET:.0%} target"
        if m.agreement >= AGREEMENT_TARGET
        else f"below the {AGREEMENT_TARGET:.0%} target"
    )
    lines += [
        "",
        f"**Judge–human agreement: {m.agreement:.0%} (kappa {m.kappa:.2f}) over {m.total} "
        f"labeled cases — {target_clause}; review {len(report.disagreements)} disagreement(s).**",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Measure judge–human agreement on the binary pass/fail verdict. Treats the human label as "
            "ground truth and reports a confusion matrix, agreement/TPR/TNR, Cohen's kappa, and every "
            "disagreement. Iterate the judge prompt until agreement is high (a >90% rule of thumb); this "
            "tool reports alignment and never gates."
        )
    )
    parser.add_argument("--scored", required=True, help="Path to the judge's scored_results.tsv (has eval_id, passed)")
    parser.add_argument(
        "--labels", required=True, help="Path to the human labels TSV (eval_id, human_passed, human_note)"
    )
    parser.add_argument("--output", default=None, help="Optional path to write the calibration report as JSON")
    args = parser.parse_args()

    scored_rows = parse_scored_tsv(args.scored)
    if not scored_rows:
        raise ValueError(f"No scored results found in {args.scored}")
    label_rows = load_labels(args.labels)

    cases = join_labels(scored_rows, label_rows)
    report = build_report(cases)

    print(render_markdown(report))

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(report.to_dict(), f, indent=2)
            f.write("\n")
        print(f"\nWrote calibration report -> {args.output}")


if __name__ == "__main__":
    main()
