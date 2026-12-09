"""Say whether a commit on main is green, leaving out checks that belong to someone else's PR.

Usage::

    uv run python scripts/main_status.py                 # main's latest commit
    uv run python scripts/main_status.py --ref <sha>     # any commit
    uv run python scripts/main_status.py --json

Exit code: 0 green, 1 red, 2 still running. Needs an authenticated ``gh``. Without ``--repo`` it uses the
repository of the current checkout.

Why this exists: Bugspray runs a PR's end-to-end suites by dispatching ``.github/workflows/stack-e2e.yml`` on
``main`` (so the harness and the result writer come from reviewed code; only the PR's candidate commit is tested).
GitHub pins every workflow run, and its job checks, to the commit the run started on, which is main's latest commit.
So main's commit page collects a ``stack-e2e`` check (and a skipped ``registered suites collect``) for every PR that
Bugspray tested while that commit was the tip. Those checks describe the PR, not main. Bugspray's own
``Bugspray / registered suites`` check carries the verdict, on the PR's head commit. This script leaves those
dispatched runs out and judges main on everything else. ``tests/stack_e2e/README.md`` has the longer explanation.

A run counts as a Bugspray dispatch only when all three match: event ``workflow_dispatch``, workflow file
``stack-e2e.yml``, and run title ``Bugspray request <id>`` (the workflow's own ``run-name``). Any other check on the
commit counts, including ``stack-e2e.yml`` runs started some other way.

A check is red when it concluded ``failure``, ``timed_out``, ``startup_failure`` or ``action_required``. ``cancelled``
does not count as red: on main it means a newer push superseded the run.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import json
import subprocess
import sys
from typing import Any

BUGSPRAY_WORKFLOW = ".github/workflows/stack-e2e.yml"
BUGSPRAY_TITLE_PREFIX = "Bugspray request "
RED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})

GREEN, RED, PENDING = "green", "red", "pending"
EXIT_CODES = {GREEN: 0, RED: 1, PENDING: 2}


@dataclass
class Status:
    """The verdict for one commit, and which checks it was based on."""

    sha: str
    state: str
    red: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    counted: int = 0
    ignored: int = 0
    ignored_red: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "state": self.state,
            "red": self.red,
            "pending": self.pending,
            "counted": self.counted,
            "ignoredBugsprayChecks": self.ignored,
            "ignoredBugsprayRed": self.ignored_red,
        }


def is_bugspray_dispatch(run: Mapping[str, Any]) -> bool:
    """True for a Stack E2E run that Bugspray dispatched on main to test a PR."""
    return (
        run.get("event") == "workflow_dispatch"
        and run.get("path") == BUGSPRAY_WORKFLOW
        and str(run.get("display_title") or "").startswith(BUGSPRAY_TITLE_PREFIX)
    )


def _is_red(check: Mapping[str, Any]) -> bool:
    return check.get("status") == "completed" and check.get("conclusion") in RED_CONCLUSIONS


def evaluate(sha: str, check_runs: Iterable[Mapping[str, Any]], workflow_runs: Iterable[Mapping[str, Any]]) -> Status:
    """Judge ``sha`` from its check runs, leaving out the jobs of Bugspray-dispatched workflow runs."""
    foreign_suites = {run.get("check_suite_id") for run in workflow_runs if is_bugspray_dispatch(run)}
    foreign_suites.discard(None)
    status = Status(sha=sha, state=GREEN)
    for check in check_runs:
        suite_id = (check.get("check_suite") or {}).get("id")
        name = str(check.get("name") or "")
        if suite_id in foreign_suites:
            status.ignored += 1
            status.ignored_red += _is_red(check)
            continue
        status.counted += 1
        if check.get("status") != "completed":
            status.pending.append(name)
        elif _is_red(check):
            status.red.append(f"{name} ({check.get('conclusion')})")
    if status.red:
        status.state = RED
    elif status.pending:
        status.state = PENDING
    return status


def _gh_lines(path: str, jq: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["gh", "api", "--paginate", path, "--jq", jq], check=True, capture_output=True, text=True
    ).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def fetch(repo: str, ref: str) -> Status:
    """Read ``ref``'s check runs and workflow runs from GitHub and evaluate them."""
    sha = subprocess.run(
        ["gh", "api", f"repos/{repo}/commits/{ref}", "--jq", ".sha"], check=True, capture_output=True, text=True
    ).stdout.strip()
    checks = _gh_lines(f"repos/{repo}/commits/{sha}/check-runs?per_page=100", ".check_runs[]")
    runs = _gh_lines(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100", ".workflow_runs[]")
    return evaluate(sha, checks, runs)


def render(status: Status) -> str:
    lines = [f"{status.sha[:12]}: {status.state} ({status.counted} checks counted)"]
    lines += [f"  red: {name}" for name in status.red]
    lines += [f"  running: {name}" for name in status.pending]
    if status.ignored:
        lines.append(
            f"  left out {status.ignored} checks from Bugspray PR runs ({status.ignored_red} red); "
            "their verdict is on each PR's 'Bugspray / registered suites' check"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default="{owner}/{repo}", help="owner/name (default: this checkout's repository)")
    parser.add_argument("--ref", default="main", help="branch, tag or commit (default: main)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)
    status = fetch(args.repo, args.ref)
    print(json.dumps(status.as_dict(), indent=2) if args.json else render(status))
    return EXIT_CODES[status.state]


if __name__ == "__main__":
    sys.exit(main())
