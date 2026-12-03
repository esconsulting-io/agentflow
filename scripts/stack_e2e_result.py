"""Write the Bugspray CI result envelope for a dispatched stack E2E run.

Usage (from .github/workflows/stack-e2e.yml, workflow_dispatch path)::

    python scripts/stack_e2e_result.py <reports-dir> <out/result.json>

Environment: ``REQUEST_JSON`` (the dispatched request), ``GITHUB_SERVER_URL``,
``GITHUB_REPOSITORY``, ``GITHUB_RUN_ID``, ``GITHUB_RUN_ATTEMPT``,
``E2E_APP_COMMIT``, and optionally ``JOB_CHECK_RUN_ID`` (``job.check_run_id``) for
``jobUrl``. The output follows Bugspray's ``suiteCiResultSchema``
(apps/shared/suite-ci.ts): every requested suite (``suiteIds``: Bugspray only
publishes a pass when all of them passed, not just ``selectedSuiteIds``) gets one outcome from
``<reports-dir>/<suite-id>/pytest-junit.xml`` (scripts/run_registered_suite.sh).
A pass needs executed tests, no failures and no skips; a missing report (the
tenant never provisioned, or the suite id is not registered) is ``blocked``. A
suite that did not pass lists each failed, errored or skipped test in
``failures`` (node id, message, a short traceback tail and the innermost
``file:line`` in the checkout), which Bugspray shows on the check run.

This is a stub until the generic Bugspray adapter lands: ``before``/``after``
echo the request's environment with ``servedCommit`` set to the candidate
commit the suites ran, because the runner has no deployed HTTPS origin of its own.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET  # nosec B405 - parses this run's own pytest report

# suiteCiFailureSchema bounds, and Bugspray's 256 KiB result limit (SUITE_CI_MAX_BYTES).
MAX_FAILURES = 100
MAX_MESSAGE = 4000
MAX_EXCERPT = 2000
EXCERPT_LINES = 30
MAX_RESULT_BYTES = 240 * 1024
_LOCATION = re.compile(r"^([^\s:][^:\n]*\.py):(\d+):", re.MULTILINE)


def _junit_root(path: Path) -> ET.Element | None:
    return ET.parse(path).getroot() if path.is_file() else None  # nosec B314


def _junit_totals(root: ET.Element | None) -> dict[str, int] | None:
    if root is None:
        return None
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    return {
        key: sum(int(suite.get(key, 0)) for suite in suites) for key in ("tests", "failures", "errors", "skipped")
    } | {"durationMs": int(sum(float(suite.get("time", 0)) for suite in suites) * 1000)}


def _module_path(classname: str, checkout: Path) -> tuple[str, str]:
    """``tests.x.test_y.TestZ`` -> (``tests/x/test_y.py``, ``TestZ``): the longest dotted prefix that is a file."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        candidate = "/".join(parts[:end]) + ".py"
        if (checkout / candidate).is_file():
            return candidate, "::".join(parts[end:])
    return "/".join(parts) + ".py", ""


def _location(text: str, checkout: Path) -> tuple[str, int] | None:
    """The innermost ``path.py:line:`` in the traceback that names a file in the checkout."""
    for path, line in reversed(_LOCATION.findall(text)):
        if not path.startswith("/") and ".." not in path.split("/") and (checkout / path).is_file():
            return path, int(line)
    return None


def _failure(case: ET.Element, checkout: Path) -> dict[str, object] | None:
    for kind in ("failure", "error", "skipped"):
        found = case.find(kind)
        if found is None:
            continue
        module, scope = _module_path(case.get("classname", ""), checkout)
        node_id = "::".join(part for part in (module, scope, case.get("name", "")) if part)
        text = (found.text or "").strip()
        message = (found.get("message") or "").strip() or (text.splitlines() or [kind])[-1]
        if kind == "skipped":
            message = f"Skipped: {message}"
        failure: dict[str, object] = {
            "nodeId": node_id[:500],
            "message": message[:MAX_MESSAGE],
            "durationMs": int(float(case.get("time", 0)) * 1000),
        }
        if text:
            failure["excerpt"] = "\n".join(text.splitlines()[-EXCERPT_LINES:])[-MAX_EXCERPT:]
        if (where := _location(text, checkout)) is not None:
            failure["file"], failure["line"] = where
        return failure
    return None


def _failures(root: ET.Element | None, checkout: Path) -> list[dict[str, object]]:
    if root is None:
        return []
    found = (_failure(case, checkout) for case in root.iter("testcase"))
    return [failure for failure in found if failure is not None][:MAX_FAILURES]


def _fit(result: dict[str, object], outcomes: list[dict[str, object]]) -> None:
    """Stay under Bugspray's result size limit: drop excerpts first, then failures past ten per suite."""
    if len(json.dumps(result)) <= MAX_RESULT_BYTES:
        return
    for outcome in outcomes:
        for failure in outcome.get("failures", []):
            failure.pop("excerpt", None)
    if len(json.dumps(result)) <= MAX_RESULT_BYTES:
        return
    for outcome in outcomes:
        if "failures" in outcome:
            outcome["failures"] = outcome["failures"][:10]


def _outcome(suite_id: str, totals: dict[str, int] | None) -> dict[str, object]:
    if totals is None:
        return {
            "suiteId": suite_id,
            "status": "blocked",
            "tests": 0,
            "skipped": 0,
            "durationMs": 0,
            "detail": "No test report was produced; see the run logs.",
        }
    failed = totals["failures"] + totals["errors"]
    passed = totals["tests"] > 0 and failed == 0 and totals["skipped"] == 0
    return {
        "suiteId": suite_id,
        "status": "passed" if passed else "failed",
        "tests": totals["tests"],
        "skipped": totals["skipped"],
        "durationMs": totals["durationMs"],
        "detail": f"{totals['tests']} tests, {failed} failed, {totals['skipped']} skipped.",
    }


def _environment(request: dict, served_commit: str) -> dict:
    environment = json.loads(json.dumps(request["environment"]))
    for service in environment["services"]:
        service["servedCommit"] = served_commit
    return environment


def main(reports: str, out: str) -> None:
    request = json.loads(os.environ["REQUEST_JSON"])
    served_commit = os.environ.get("E2E_APP_COMMIT", "")
    repository_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
    # Bugspray binds the result to this exact attempt (apps/shared/registered-suites.ts registeredSuiteRunUrl).
    run_url = f"{repository_url}/actions/runs/{os.environ['GITHUB_RUN_ID']}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}"
    environment = _environment(request, served_commit)
    checkout = Path(reports).parent
    outcomes = []
    for suite_id in request["suiteIds"]:
        root = _junit_root(Path(reports) / suite_id / "pytest-junit.xml")
        outcome = _outcome(suite_id, _junit_totals(root))
        if outcome["status"] == "failed" and (failures := _failures(root, checkout)):
            outcome["failures"] = failures
        outcomes.append(outcome)
    result = {
        "schemaVersion": 1,
        "requestId": request["requestId"],
        "attempt": request["attempt"],
        "runId": os.environ["GITHUB_RUN_ID"],
        "runAttempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "artifactUrl": run_url,
        "before": environment,
        "after": environment,
        "outcomes": outcomes,
    }
    if (job := os.environ.get("JOB_CHECK_RUN_ID", "")).isdigit():
        # Bugspray accepts only this run's job URLs: <repository>/actions/runs/<run id>/job/<job id>.
        result["jobUrl"] = f"{repository_url}/actions/runs/{os.environ['GITHUB_RUN_ID']}/job/{job}"
    _fit(result, outcomes)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps([{key: value for key, value in o.items() if key != "failures"} for o in outcomes]))


if __name__ == "__main__":
    main(*sys.argv[1:])
