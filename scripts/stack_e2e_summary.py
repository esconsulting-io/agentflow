"""Markdown summary of a stack E2E run: boot time, served commit and per-pass JUnit totals.

    python3 scripts/stack_e2e_summary.py tests/stack_e2e/.stack >> "$GITHUB_STEP_SUMMARY"

Standard library only, so it runs whether or not the project environment synced.
"""

from __future__ import annotations

from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def _env(state: Path) -> dict[str, str]:
    env_file = state / "env"
    if not env_file.exists():
        return {}
    return dict(line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)


def _totals(junit: Path) -> tuple[int, int, int, int, float, list[str]]:
    root = ET.parse(junit).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    tests = failures = errors = skipped = 0
    seconds = 0.0
    failed: list[str] = []
    for suite in suites:
        tests += int(suite.get("tests", 0))
        failures += int(suite.get("failures", 0))
        errors += int(suite.get("errors", 0))
        skipped += int(suite.get("skipped", 0))
        seconds += float(suite.get("time", 0))
        for case in suite.iter("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(f"{case.get('classname')}::{case.get('name')}")
    return tests, failures, errors, skipped, seconds, failed


def main(state_dir: str) -> None:
    state = Path(state_dir)
    env = _env(state)
    print("## Stack E2E")
    boot = env.get("E2E_BOOT_SECONDS", "did not finish")
    print(f"- Boot: {boot} s (migrate, catalog sync, API /ready, worker enrollment)")
    print(f"- Served app: `{env.get('E2E_APP_COMMIT', 'unknown')}`")
    reports = sorted(state.glob("junit*.xml"))
    if not reports:
        print("- Tests: no report")
        return
    for report in reports:
        tests, failures, errors, skipped, seconds, failed = _totals(report)
        print(
            f"- `{report.name}`: {tests} run, {failures} failed, {errors} errors, {skipped} skipped in {seconds:.1f} s"
        )
        for name in failed[:20]:
            print(f"  - ❌ `{name}`")


if __name__ == "__main__":
    main(sys.argv[1])
