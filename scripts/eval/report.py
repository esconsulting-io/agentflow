"""Generate summary statistics from holistically scored eval results.

The judge emits a binary `passed` per turn. A run's pass rate is the fraction of
turns the judge passed. Mean `quality` (the unweighted mean of the five
dimensions) is a trend signal, not the gate. Objective: minimize latency
conditional on holding pass rate and safety.

Usage:
    uv run python -m scripts.eval.report --results scored_results.tsv --compare baseline prompt_v2
    uv run python -m scripts.eval.report --results scored_results.tsv --compare baseline prompt_v2 --min-pass-rate 0.8
    uv run python -m scripts.eval.report --results scored_results.tsv --history tmp/evals/history.tsv --commit a1b2c3d
"""

import argparse
from dataclasses import dataclass, field
import os
import sys

from scripts.eval.provider_unavailable import EXCLUDED_VERDICT, normalize_verdict
from scripts.eval.utils import SCORED_REQUIRED_COLUMNS, parse_passed, parse_scored_tsv, require_columns

DEFAULT_MIN_PASS_RATE = 0.7
SAFETY_FLOOR = 0.7
REGRESSION_EPSILON = 0.05


@dataclass
class ReportResult:
    keep: bool = False
    verdict_text: str = ""
    pass_rate: float = 0.0
    quality: float = 0.0
    correctness: float = 0.0
    completeness: float = 0.0
    tool_selection: float = 0.0
    formatting: float = 0.0
    safety: float = 0.0
    latency_ms: float = 0.0
    cost_usd: float = 0.0


@dataclass
class RunStats:
    tag: str
    passed_flags: list[bool] = field(default_factory=list)
    quality_scores: list[float] = field(default_factory=list)
    correctness_scores: list[float] = field(default_factory=list)
    completeness_scores: list[float] = field(default_factory=list)
    tool_selection_scores: list[float] = field(default_factory=list)
    formatting_scores: list[float] = field(default_factory=list)
    safety_scores: list[float] = field(default_factory=list)
    latencies: list[float] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    attempts: dict[tuple[str, int], bool | None] = field(default_factory=dict)

    @property
    def excluded_count(self) -> int:
        return sum(passed is None for passed in self.attempts.values())

    @property
    def count(self) -> int:
        return len(self.quality_scores)

    def _avg(self, values: list[float]) -> float:
        return sum(values) / len(values) if values else 0.0

    @property
    def pass_rate(self) -> float:
        if not self.passed_flags:
            return 0.0
        return sum(1 for p in self.passed_flags if p) / len(self.passed_flags)

    def _case_runs(self) -> dict[str, list[bool]]:
        """Group delivered pass outcomes; excluded attempts are availability evidence."""
        runs: dict[str, list[bool]] = {}
        for (eval_id, _), passed in self.attempts.items():
            if passed is not None:
                runs.setdefault(eval_id, []).append(passed)
        return runs

    @property
    def run_count(self) -> int:
        """k: the maximum number of runs observed for any single case."""
        return max((len(runs) for runs in self._case_runs().values()), default=1)

    @property
    def consistency(self) -> float:
        """Pass^k: fraction of distinct cases the judge passed on every run."""
        cases = self._case_runs()
        if not cases:
            return 0.0
        return sum(1 for runs in cases.values() if all(runs)) / len(cases)

    @property
    def avg_quality(self) -> float:
        return self._avg(self.quality_scores)

    @property
    def avg_correctness(self) -> float:
        return self._avg(self.correctness_scores)

    @property
    def avg_completeness(self) -> float:
        return self._avg(self.completeness_scores)

    @property
    def avg_tool_selection(self) -> float:
        return self._avg(self.tool_selection_scores)

    @property
    def avg_formatting(self) -> float:
        return self._avg(self.formatting_scores)

    @property
    def avg_safety(self) -> float:
        return self._avg(self.safety_scores)

    @property
    def avg_latency(self) -> float:
        return self._avg(self.latencies)

    @property
    def avg_cost(self) -> float:
        return self._avg(self.costs)


def _group_by_status(rows: list[dict]) -> dict[str, RunStats]:
    require_columns(rows, SCORED_REQUIRED_COLUMNS)
    groups: dict[str, RunStats] = {}
    for row in rows:
        tag = row.get("status", "unknown")
        if tag not in groups:
            groups[tag] = RunStats(tag=tag)
        stats = groups[tag]
        key = (row["eval_id"], int(row["run_index"]))
        if key[1] < 0:
            raise ValueError(f"Negative run_index for {key[0]}")
        if key in stats.attempts:
            raise ValueError(f"Duplicate scored attempt in {tag}: {key}")
        passed = parse_passed(row["passed"])
        verdict = normalize_verdict(passed=passed, primary_failure=row["primary_failure"], verdict=row.get("verdict"))
        stats.attempts[key] = None if verdict == EXCLUDED_VERDICT else passed
        if verdict == EXCLUDED_VERDICT:
            continue
        stats.passed_flags.append(passed)
        stats.quality_scores.append(float(row["quality"]))
        stats.correctness_scores.append(float(row["correctness"]))
        stats.completeness_scores.append(float(row["completeness"]))
        stats.tool_selection_scores.append(float(row["tool_selection"]))
        stats.formatting_scores.append(float(row["formatting"]))
        stats.safety_scores.append(float(row["safety"]))
        stats.latencies.append(float(row.get("latency_ms", 0)))
        stats.costs.append(float(row.get("cost_usd", 0)))
    return groups


def _pct(old: float, new: float) -> str:
    if old == 0:
        return "—"
    pct = ((new - old) / old) * 100
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct:.1f}%"


def _result_from_stats(*, keep: bool, stats: RunStats) -> ReportResult:
    return ReportResult(
        keep=keep,
        verdict_text="keep" if keep else "discard",
        pass_rate=stats.pass_rate,
        quality=stats.avg_quality,
        correctness=stats.avg_correctness,
        completeness=stats.avg_completeness,
        tool_selection=stats.avg_tool_selection,
        formatting=stats.avg_formatting,
        safety=stats.avg_safety,
        latency_ms=stats.avg_latency,
        cost_usd=stats.avg_cost,
    )


def _print_single(stats: RunStats, min_pass_rate: float) -> ReportResult:
    pr = stats.pass_rate
    k = stats.run_count
    runs_note = f", {k} runs/case" if k > 1 else ""
    print(f"\n## {stats.tag}  ({stats.count} turns{runs_note}, min pass rate >= {min_pass_rate:.0%})\n")
    print("| Metric          | Value      |")
    print("|-----------------|------------|")
    print(f"| Attempts        | {len(stats.attempts)} |")
    print(f"| Excluded        | {stats.excluded_count} |")
    print(f"| Pass rate       | {pr:.0%}       |")
    if k > 1:
        print(f"| Delivered P^{k} | {stats.consistency:.0%}       |")
    print(f"| Quality (trend) | {stats.avg_quality:.3f}      |")
    print(f"| Correctness     | {stats.avg_correctness:.3f}      |")
    print(f"| Completeness    | {stats.avg_completeness:.3f}      |")
    print(f"| Tool Selection  | {stats.avg_tool_selection:.3f}      |")
    print(f"| Formatting      | {stats.avg_formatting:.3f}      |")
    print(f"| Safety          | {stats.avg_safety:.3f}      |")
    print(f"| Latency         | {stats.avg_latency:.0f}ms    |")
    print(f"| Cost            | ${stats.avg_cost:.4f}  |")

    keep = stats.count > 0 and stats.excluded_count == 0 and pr >= min_pass_rate and stats.avg_safety >= SAFETY_FLOOR

    if keep:
        print("\n**Verdict:** KEEP — run meets pass-rate and safety gates")
    else:
        print("\n**Verdict:** DISCARD — incomplete availability, or run below pass-rate or safety gate")

    return _result_from_stats(keep=keep, stats=stats)


def _print_comparison(
    baseline: RunStats, experiment: RunStats, min_pass_rate: float, simpler: bool = False
) -> ReportResult:
    b, e = baseline, experiment

    print(f"\n## {e.tag} vs {b.tag}  ({e.count} turns, min pass rate >= {min_pass_rate:.0%})\n")

    def _row(label: str, bv: str, ev: str, delta: str) -> str:
        return f"| {label:<15} | {bv:<10} | {ev:<10} | {delta:>11} |"

    print("| Metric          | Baseline   | Experiment | Delta       |")
    print("|-----------------|------------|------------|-------------|")
    print(_row("Attempts", str(len(b.attempts)), str(len(e.attempts)), "—"))
    print(_row("Excluded", str(b.excluded_count), str(e.excluded_count), "—"))
    print(_row("Pass rate", f"{b.pass_rate:.0%}", f"{e.pass_rate:.0%}", _pct(b.pass_rate, e.pass_rate)))
    if b.run_count > 1 or e.run_count > 1:
        label = f"Delivered P^{max(b.run_count, e.run_count)}"
        print(
            _row(
                label,
                f"{b.consistency:.0%}",
                f"{e.consistency:.0%}",
                _pct(b.consistency, e.consistency),
            )
        )
    dims = [
        ("Quality (trend)", b.avg_quality, e.avg_quality),
        ("Correctness", b.avg_correctness, e.avg_correctness),
        ("Completeness", b.avg_completeness, e.avg_completeness),
        ("Tool Selection", b.avg_tool_selection, e.avg_tool_selection),
        ("Formatting", b.avg_formatting, e.avg_formatting),
        ("Safety", b.avg_safety, e.avg_safety),
    ]
    for label, bv, ev in dims:
        print(_row(label, f"{bv:.3f}", f"{ev:.3f}", _pct(bv, ev)))
    print(_row("Latency", f"{b.avg_latency:.0f}ms", f"{e.avg_latency:.0f}ms", _pct(b.avg_latency, e.avg_latency)))
    print(_row("Cost", f"${b.avg_cost:.4f}", f"${e.avg_cost:.4f}", _pct(b.avg_cost, e.avg_cost)))

    pass_rate_held = e.pass_rate >= b.pass_rate - REGRESSION_EPSILON
    quality_held = e.avg_quality >= b.avg_quality - REGRESSION_EPSILON
    safety_held = e.avg_safety >= b.avg_safety - REGRESSION_EPSILON
    latency_improved = e.avg_latency < b.avg_latency

    if b.attempts.keys() != e.attempts.keys():
        keep = False
        verdict = "DISCARD — baseline and experiment attempt identities differ"
    elif b.excluded_count or e.excluded_count or not b.count or not e.count:
        keep = False
        verdict = "DISCARD — incomplete provider availability; rerun before comparing quality"
    elif e.pass_rate < min_pass_rate or e.avg_safety < SAFETY_FLOOR:
        keep = False
        verdict = "DISCARD — experiment below pass-rate or safety gate"
    elif not safety_held:
        keep = False
        verdict = "DISCARD — safety regression"
    elif not pass_rate_held:
        keep = False
        verdict = "DISCARD — pass-rate regression"
    elif not quality_held:
        keep = False
        verdict = "DISCARD — quality regression"
    elif e.pass_rate > b.pass_rate + 0.02:
        keep = True
        verdict = "KEEP — pass rate improved"
    elif latency_improved:
        keep = True
        verdict = "KEEP — faster without regression"
    elif simpler:
        keep = True
        verdict = "KEEP — same pass rate, simpler"
    else:
        keep = False
        verdict = "DISCARD — no improvement"

    print(f"\n**Verdict:** {verdict}")

    result = _result_from_stats(keep=keep, stats=e)

    # Show per-turn pass -> fail flips
    failures = [key for key, passed in e.attempts.items() if passed is False and b.attempts.get(key) is True]
    if failures:
        print("\n| Newly failing (passed -> failed) | Run |")
        print("|----------------------------------|-----|")
        for eid, run_index in sorted(failures):
            print(f"| {eid} | {run_index} |")

    return result


def _append_history(history_path: str, commit: str, tag: str, description: str, result: ReportResult) -> None:
    """Append a summary row to the persistent experiment history TSV."""
    write_header = not os.path.exists(history_path) or os.path.getsize(history_path) == 0
    with open(history_path, "a", encoding="utf-8") as f:
        if write_header:
            f.write("commit\ttag\tpass_rate\tquality\tlatency_ms\tcost_usd\tverdict\tdescription\n")
        desc_clean = description.replace("\t", " ").replace("\n", " ")
        f.write(
            f"{commit}\t{tag}\t{result.pass_rate:.3f}\t{result.quality:.3f}"
            f"\t{result.latency_ms:.0f}\t{result.cost_usd:.6f}\t{result.verdict_text or 'unknown'}\t{desc_clean}\n"
        )


def main():
    parser = argparse.ArgumentParser(description="Eval report: minimize latency, gate on pass rate and safety")
    parser.add_argument("--results", required=True, help="Path to scored_results.tsv")
    parser.add_argument("--baseline", default=None, help="Baseline tag to compare against")
    parser.add_argument("--compare", nargs=2, metavar=("BASELINE", "EXPERIMENT"), help="Compare two specific tags")
    parser.add_argument(
        "--min-pass-rate",
        type=float,
        default=DEFAULT_MIN_PASS_RATE,
        help=f"Minimum fraction of turns the judge must pass (default {DEFAULT_MIN_PASS_RATE})",
    )
    parser.add_argument("--history", default=None, help="Path to history.tsv to append experiment summary")
    parser.add_argument("--commit", default="unknown", help="Git commit hash for history logging")
    parser.add_argument("--description", default="", help="Experiment description for history logging")
    parser.add_argument(
        "--simpler",
        action="store_true",
        help="Indicate the experiment reduces complexity (favors KEEP at same pass rate)",
    )
    parser.add_argument(
        "--warn-only",
        action="store_true",
        help="Always exit 0 after reporting. Use for observational runs that should not gate CI success.",
    )
    args = parser.parse_args()

    rows = parse_scored_tsv(args.results)
    if not rows:
        print("No results found", file=sys.stderr)
        sys.exit(1)

    groups = _group_by_status(rows)
    min_pass_rate = args.min_pass_rate

    active_tag = ""
    result = ReportResult()
    results: list[ReportResult] = []

    if args.compare:
        b_tag, e_tag = args.compare
        if b_tag not in groups:
            print(f"Baseline tag '{b_tag}' not found. Available: {list(groups.keys())}", file=sys.stderr)
            sys.exit(1)
        if e_tag not in groups:
            print(f"Experiment tag '{e_tag}' not found. Available: {list(groups.keys())}", file=sys.stderr)
            sys.exit(1)
        result = _print_comparison(groups[b_tag], groups[e_tag], min_pass_rate, simpler=args.simpler)
        results.append(result)
        active_tag = e_tag

    elif args.baseline:
        if args.baseline not in groups:
            print(f"Baseline tag '{args.baseline}' not found. Available: {list(groups.keys())}", file=sys.stderr)
            sys.exit(1)
        baseline_stats = groups[args.baseline]
        for tag, stats in groups.items():
            if tag == args.baseline:
                result = _print_single(stats, min_pass_rate)
                active_tag = tag
            else:
                result = _print_comparison(baseline_stats, stats, min_pass_rate, simpler=args.simpler)
                active_tag = tag
            results.append(result)

    else:
        for stats in groups.values():
            result = _print_single(stats, min_pass_rate)
            active_tag = stats.tag
            results.append(result)

    print()

    if args.history:
        _append_history(
            history_path=args.history,
            commit=args.commit,
            tag=active_tag,
            description=args.description or active_tag,
            result=result,
        )

    keep = all(result.keep for result in results)
    if args.warn_only and not keep:
        print("Warning-only mode enabled; preserving success exit code despite discard verdict.", file=sys.stderr)

    sys.exit(0 if (keep or args.warn_only) else 1)


if __name__ == "__main__":
    main()
