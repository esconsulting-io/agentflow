"""Generate summary statistics from scored eval results.

Objective: minimize latency conditional on quality >= threshold.
Runs that fail the quality gate are rejected regardless of speed.

Usage:
    python -m scripts.eval.report --results scored_results.tsv --compare baseline prompt_v2
    python -m scripts.eval.report --results scored_results.tsv --compare baseline prompt_v2 --quality-gate 0.7
    python -m scripts.eval.report --results scored_results.tsv --history eval_datasets/history.tsv --commit a1b2c3d
"""

import argparse
import os
import sys
from dataclasses import dataclass, field

DEFAULT_QUALITY_GATE = 0.6

_last_verdict: dict[str, bool | str] = {"keep": False, "verdict_text": ""}
_last_experiment_stats: dict[str, float] = {}


@dataclass
class RunStats:
    tag: str
    quality_scores: list[float] = field(default_factory=list)
    latencies: list[float] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    eval_ids: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.quality_scores)

    @property
    def avg_quality(self) -> float:
        return sum(self.quality_scores) / len(self.quality_scores) if self.quality_scores else 0.0

    @property
    def avg_latency(self) -> float:
        return sum(self.latencies) / len(self.latencies) if self.latencies else 0.0

    @property
    def avg_cost(self) -> float:
        return sum(self.costs) / len(self.costs) if self.costs else 0.0

    def pass_rate(self, gate: float) -> float:
        if not self.quality_scores:
            return 0.0
        return sum(1 for q in self.quality_scores if q >= gate) / len(self.quality_scores)


def _parse_scored_tsv(path: str) -> list[dict]:
    rows = []
    with open(path) as f:
        header = f.readline().strip().split("\t")
        for line in f:
            parts = line.strip().split("\t")
            if len(parts) >= len(header):
                rows.append(dict(zip(header, parts)))
    return rows


def _group_by_status(rows: list[dict]) -> dict[str, RunStats]:
    groups: dict[str, RunStats] = {}
    for row in rows:
        tag = row.get("status", "unknown")
        if tag not in groups:
            groups[tag] = RunStats(tag=tag)
        stats = groups[tag]
        stats.quality_scores.append(float(row.get("quality", 0)))
        stats.latencies.append(float(row.get("latency_ms", 0)))
        stats.costs.append(float(row.get("cost_usd", 0)))
        stats.eval_ids.append(row.get("eval_id", ""))
    return groups


def _pct(old: float, new: float) -> str:
    if old == 0:
        return "—"
    pct = ((new - old) / old) * 100
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct:.1f}%"


def _print_single(stats: RunStats, gate: float) -> None:
    pr = stats.pass_rate(gate)
    print(f"\n## {stats.tag}  ({stats.count} turns, quality gate >= {gate})\n")
    print("| Metric     | Value      |")
    print("|------------|------------|")
    print(f"| Quality    | {stats.avg_quality:.3f}      |")
    print(f"| Pass rate  | {pr:.0%}       |")
    print(f"| Latency    | {stats.avg_latency:.0f}ms    |")
    print(f"| Cost       | ${stats.avg_cost:.4f}  |")

    _last_experiment_stats.update({
        "quality": stats.avg_quality,
        "latency_ms": stats.avg_latency,
        "cost_usd": stats.avg_cost,
    })


def _print_comparison(baseline: RunStats, experiment: RunStats, gate: float) -> None:
    b, e = baseline, experiment
    b_pr, e_pr = b.pass_rate(gate), e.pass_rate(gate)

    print(f"\n## {e.tag} vs {b.tag}  ({e.count} turns, quality gate >= {gate})\n")
    print("| Metric     | Baseline   | Experiment | Delta       |")
    print("|------------|------------|------------|-------------|")
    print(f"| Quality    | {b.avg_quality:.3f}      | {e.avg_quality:.3f}      | {_pct(b.avg_quality, e.avg_quality):>11} |")
    print(f"| Pass rate  | {b_pr:.0%}       | {e_pr:.0%}       | {_pct(b_pr, e_pr):>11} |")
    print(f"| Latency    | {b.avg_latency:.0f}ms    | {e.avg_latency:.0f}ms    | {_pct(b.avg_latency, e.avg_latency):>11} |")
    print(f"| Cost       | ${b.avg_cost:.4f}  | ${e.avg_cost:.4f}  | {_pct(b.avg_cost, e.avg_cost):>11} |")

    quality_held = e.avg_quality >= b.avg_quality - 0.05
    pass_rate_held = e_pr >= b_pr - 0.05
    latency_improved = e.avg_latency < b.avg_latency

    if not quality_held or not pass_rate_held:
        keep = False
        verdict = "DISCARD — quality regression"
    elif latency_improved:
        keep = True
        verdict = "KEEP — faster without quality loss"
    else:
        keep = False
        verdict = "DISCARD — not faster"

    print(f"\n**Verdict:** {verdict}")
    _last_verdict["keep"] = keep
    _last_verdict["verdict_text"] = "keep" if keep else "discard"

    _last_experiment_stats.update({
        "quality": e.avg_quality,
        "latency_ms": e.avg_latency,
        "cost_usd": e.avg_cost,
    })

    if b.count == e.count and b.count > 0:
        failures = []
        for i in range(b.count):
            if e.quality_scores[i] < gate and b.quality_scores[i] >= gate:
                failures.append((e.eval_ids[i], b.quality_scores[i], e.quality_scores[i]))

        if failures:
            print(f"\n| Newly failing (below {gate}) | Baseline | Experiment |")
            print("|------------------------------|----------|------------|")
            for eid, bq, eq in failures:
                print(f"| {eid} | {bq:.3f} | {eq:.3f} |")


def _append_history(history_path: str, commit: str, tag: str, description: str) -> None:
    """Append a summary row to the persistent experiment history TSV."""
    quality = _last_experiment_stats.get("quality", 0.0)
    latency = _last_experiment_stats.get("latency_ms", 0.0)
    cost = _last_experiment_stats.get("cost_usd", 0.0)
    verdict = _last_verdict.get("verdict_text", "unknown")

    write_header = not os.path.exists(history_path) or os.path.getsize(history_path) == 0
    with open(history_path, "a") as f:
        if write_header:
            f.write("commit\ttag\tquality\tlatency_ms\tcost_usd\tverdict\tdescription\n")
        desc_clean = description.replace("\t", " ").replace("\n", " ")
        f.write(f"{commit}\t{tag}\t{quality:.3f}\t{latency:.0f}\t{cost:.6f}\t{verdict}\t{desc_clean}\n")


def main():
    parser = argparse.ArgumentParser(description="Eval report: minimize latency, gate on quality")
    parser.add_argument("--results", required=True, help="Path to scored_results.tsv")
    parser.add_argument("--baseline", default=None, help="Baseline tag to compare against")
    parser.add_argument("--compare", nargs=2, metavar=("BASELINE", "EXPERIMENT"), help="Compare two specific tags")
    parser.add_argument("--quality-gate", type=float, default=DEFAULT_QUALITY_GATE, help=f"Minimum quality to pass (default {DEFAULT_QUALITY_GATE})")
    parser.add_argument("--history", default=None, help="Path to history.tsv to append experiment summary")
    parser.add_argument("--commit", default="unknown", help="Git commit hash for history logging")
    parser.add_argument("--description", default="", help="Experiment description for history logging")
    args = parser.parse_args()

    rows = _parse_scored_tsv(args.results)
    if not rows:
        print("No results found", file=sys.stderr)
        sys.exit(1)

    groups = _group_by_status(rows)
    gate = args.quality_gate

    active_tag = ""

    if args.compare:
        b_tag, e_tag = args.compare
        if b_tag not in groups:
            print(f"Baseline tag '{b_tag}' not found. Available: {list(groups.keys())}", file=sys.stderr)
            sys.exit(1)
        if e_tag not in groups:
            print(f"Experiment tag '{e_tag}' not found. Available: {list(groups.keys())}", file=sys.stderr)
            sys.exit(1)
        _print_comparison(groups[b_tag], groups[e_tag], gate)
        active_tag = e_tag

    elif args.baseline:
        if args.baseline not in groups:
            print(f"Baseline tag '{args.baseline}' not found. Available: {list(groups.keys())}", file=sys.stderr)
            sys.exit(1)
        baseline_stats = groups[args.baseline]
        for tag, stats in groups.items():
            if tag == args.baseline:
                _print_single(stats, gate)
                active_tag = tag
            else:
                _print_comparison(baseline_stats, stats, gate)
                active_tag = tag

    else:
        for stats in groups.values():
            _print_single(stats, gate)
            active_tag = stats.tag

    print()

    if args.history:
        _append_history(
            history_path=args.history,
            commit=args.commit,
            tag=active_tag,
            description=args.description or active_tag,
        )

    sys.exit(0 if _last_verdict["keep"] else 1)


if __name__ == "__main__":
    main()
