"""Shrink-only known-failures list for the context tenant-routing CI leg (SEC-3).

As a pytest plugin (``-p scripts.ci_known_failures`` with ``CI_KNOWN_FAILURES_FILE`` set), every listed node ID is
marked non-strict xfail. A listed test that fails stays non-blocking; any other failure blocks. A listed test that
passes is reported as a GitHub warning and written to ``$CI_REPORT_DIR/known-failures-now-passing.txt``, so its entry
gets removed.

As a script, it checks that the list only shrinks against a base revision:

    python scripts/ci_known_failures.py check --base origin/main
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # The shrink check runs without pytest installed; the plugin hooks import it lazily.
    import pytest

_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LIST = Path("verification/context_routing_known_failures.txt")
_ENV_FILE = "CI_KNOWN_FAILURES_FILE"
_PASSING_REPORT = "known-failures-now-passing.txt"


def parse_entries(text: str) -> list[str]:
    """Node IDs in list order; blank lines and ``#`` comments are ignored."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def format_errors(entries: list[str]) -> list[str]:
    errors = [f"duplicate entry: {entry}" for entry in sorted({e for e in entries if entries.count(e) > 1})]
    if entries != sorted(entries):
        errors.append("entries must be sorted (run: sort -o <file> after the header)")
    errors.extend(f"not a tests/ node ID: {entry}" for entry in entries if not entry.startswith("tests/"))
    return errors


def added_entries(current: Iterable[str], base: Iterable[str]) -> list[str]:
    return sorted(set(current) - set(base))


def _base_text(base: str, path: Path) -> str | None:
    result = subprocess.run(
        ["git", "show", f"{base}:{path.as_posix()}"], cwd=_ROOT, capture_output=True, text=True, check=False
    )
    return result.stdout if result.returncode == 0 else None


def check(base: str, path: Path = DEFAULT_LIST) -> int:
    current = parse_entries((_ROOT / path).read_text(encoding="utf-8"))
    errors = format_errors(current)
    base_text = _base_text(base, path)
    if base_text is not None:
        errors.extend(
            f"new known failure: {entry}. The list only shrinks: bind tenant_context instead of listing the test."
            for entry in added_entries(current, parse_entries(base_text))
        )
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Known-failures list OK ({len(current)} entries).")
    return 0


# --- pytest plugin -------------------------------------------------------------------------------------------------

_listed: frozenset[str] = frozenset()
_now_passing: list[str] = []


def pytest_configure(config: pytest.Config) -> None:  # noqa: ARG001 - pytest hook signature
    global _listed
    path = os.environ.get(_ENV_FILE, "").strip()
    _listed = frozenset(parse_entries(Path(path).read_text(encoding="utf-8"))) if path else frozenset()
    _now_passing.clear()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:  # noqa: ARG001
    import pytest

    for item in items:
        if item.nodeid in _listed:
            item.add_marker(pytest.mark.xfail(strict=False, reason=f"listed in {DEFAULT_LIST}"))


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.nodeid in _listed and report.when == "call" and report.passed and hasattr(report, "wasxfail"):
        _now_passing.append(report.nodeid)


def pytest_terminal_summary(terminalreporter, exitstatus, config: pytest.Config) -> None:  # noqa: ARG001
    if not _now_passing:
        return
    terminalreporter.section("known failures now passing")
    for nodeid in _now_passing:
        terminalreporter.write_line(nodeid)
        print(f"::warning file={DEFAULT_LIST}::{nodeid} now passes in context routing; remove it from the list")
    report_dir = Path(os.environ.get("CI_REPORT_DIR", "test-reports"))
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / _PASSING_REPORT).write_text("\n".join(_now_passing) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    check_parser = sub.add_parser("check", help="fail if the list grew against --base or is malformed")
    check_parser.add_argument("--base", required=True, help="git revision to compare against, e.g. origin/main")
    check_parser.add_argument("--file", type=Path, default=DEFAULT_LIST)
    args = parser.parse_args(argv)
    return check(args.base, args.file)


if __name__ == "__main__":
    raise SystemExit(main())
