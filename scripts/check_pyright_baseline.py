"""Reject new type warnings while retaining zero errors.

Each legacy warning is keyed by (file, rule, message) with a count. The containing function and statement are
deliberately not part of the key: splitting a function (ORG-1) moves warnings onto new helpers without adding any,
and that must not fail the gate. A new message, a new rule, or a higher count in a file still fails.

The baseline only shrinks: ``--write-baseline`` records resolved warnings and refuses to record any warning the
current baseline lacks. Once the baseline is empty the gate therefore blocks every warning, with no way to reopen it.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_KEY_FIELDS = ("path", "rule", "message")


def _key(entry: dict) -> str:
    return json.dumps({field: entry[field] for field in _KEY_FIELDS}, sort_keys=True, ensure_ascii=False)


def diagnostic_counts(report: dict, root: Path) -> Counter[str]:
    diagnostics = report["generalDiagnostics"]
    if report["summary"]["filesAnalyzed"] < 1:
        raise ValueError("Pyright did not analyze any source files")
    if report["summary"]["errorCount"] != 0 or any(d["severity"] == "error" for d in diagnostics):
        for diagnostic in diagnostics:
            if diagnostic["severity"] == "error":
                print(f"{diagnostic['file']}: {diagnostic['message']}")
        raise ValueError("Pyright errors must remain zero")
    warnings = [d for d in diagnostics if d["severity"] == "warning"]
    if len(warnings) != report["summary"]["warningCount"]:
        raise ValueError("Incomplete Pyright warning report")
    result: Counter[str] = Counter()
    for diagnostic in warnings:
        relative = Path(diagnostic["file"]).resolve().relative_to(root).as_posix()
        result[_key({"path": relative, "rule": diagnostic["rule"], "message": diagnostic["message"]})] += 1
    return result


def load_baseline(path: Path) -> Counter[str]:
    baseline: Counter[str] = Counter()
    for entry in json.loads(path.read_text()):
        count = entry["count"]
        if type(count) is not int or count < 1:
            raise ValueError("Baseline diagnostic counts must be positive integers")
        if set(entry) != {*_KEY_FIELDS, "count"}:
            raise ValueError(f"Baseline entries hold exactly {', '.join(_KEY_FIELDS)} and count: {entry}")
        baseline[_key(entry)] += count
    return baseline


def serialize(counts: Counter[str]) -> str:
    return json.dumps([{**json.loads(key), "count": count} for key, count in sorted(counts.items())], indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="Complete pyright --outputjson report")
    parser.add_argument("--root", type=Path, default=_ROOT)
    parser.add_argument(
        "--write-baseline", action="store_true", help="Explicitly replace the reviewed legacy inventory"
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    actual = diagnostic_counts(json.loads(args.report.read_text()), root)
    baseline_path = root / "verification/pyright_warning_baseline.json"
    baseline = load_baseline(baseline_path) if baseline_path.exists() else None
    if args.write_baseline:
        grown = actual - baseline if baseline is not None else Counter()
        if grown:
            for key, count in sorted(grown.items()):
                diagnostic = json.loads(key)
                print(f"Not recorded, fix it: {diagnostic['path']} {diagnostic['rule']} x{count}")
                print(diagnostic["message"])
            print("The warning baseline only shrinks; --write-baseline records resolved warnings, never new ones.")
            return 1
        baseline_path.write_text(serialize(actual))
        print(f"Recorded {actual.total()} reviewed legacy warnings across {len(actual)} (file, rule, message) keys.")
        return 0
    if baseline is None:
        raise ValueError(f"Missing {baseline_path.relative_to(root)}; it lists the legacy warnings, [] for none")
    for label, difference in (("New", actual - baseline), ("Resolved; remove from baseline", baseline - actual)):
        for key, count in sorted(difference.items()):
            diagnostic = json.loads(key)
            print(f"{label}: {diagnostic['path']} {diagnostic['rule']} x{count}")
            print(diagnostic["message"])
    if actual != baseline:
        return 1
    if not baseline:
        print("Pyright passed: zero errors and zero warnings; any warning fails the gate.")
        return 0
    print(f"Pyright passed: zero errors, {actual.total()} unchanged legacy warnings; new diagnostics are blocked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
