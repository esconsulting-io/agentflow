"""Write the Bugspray CI result envelope for a dispatched stack E2E run.

Usage (from .github/workflows/stack-e2e.yml, workflow_dispatch path)::

    python scripts/stack_e2e_result.py <reports-dir> <out/result.json>

Environment: ``REQUEST_JSON`` (the dispatched request), ``GITHUB_SERVER_URL``,
``GITHUB_REPOSITORY``, ``GITHUB_RUN_ID``, ``GITHUB_RUN_ATTEMPT``,
``E2E_APP_COMMIT``. The output follows Bugspray's ``suiteCiResultSchema``
(apps/shared/suite-ci.ts): every requested suite (``suiteIds``: Bugspray only
publishes a pass when all of them passed, not just ``selectedSuiteIds``) gets one outcome from
``<reports-dir>/<suite-id>/pytest-junit.xml`` (scripts/run_registered_suite.sh).
A pass needs executed tests, no failures and no skips; a missing report (the
tenant never provisioned, or the suite id is not registered) is ``blocked``.

This is a stub until the generic Bugspray adapter lands: ``before``/``after``
echo the request's environment with ``servedCommit`` set to the candidate
commit the suites ran, because the runner has no deployed HTTPS origin of its own.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import xml.etree.ElementTree as ET  # nosec B405 - parses this run's own pytest report


def _junit_totals(path: Path) -> dict[str, int] | None:
    if not path.is_file():
        return None
    root = ET.parse(path).getroot()  # nosec B314
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    return {
        key: sum(int(suite.get(key, 0)) for suite in suites) for key in ("tests", "failures", "errors", "skipped")
    } | {"durationMs": int(sum(float(suite.get("time", 0)) for suite in suites) * 1000)}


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
    result = {
        "schemaVersion": 1,
        "requestId": request["requestId"],
        "attempt": request["attempt"],
        "runId": os.environ["GITHUB_RUN_ID"],
        "runAttempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "artifactUrl": run_url,
        "before": environment,
        "after": environment,
        "outcomes": [
            _outcome(suite_id, _junit_totals(Path(reports) / suite_id / "pytest-junit.xml"))
            for suite_id in request["suiteIds"]
        ],
    }
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["outcomes"]))


if __name__ == "__main__":
    main(*sys.argv[1:])
