"""scripts/main_status.py: Bugspray-dispatched Stack E2E jobs on main don't decide whether main is green."""

from __future__ import annotations

from typing import Any

from scripts.main_status import EXIT_CODES, GREEN, PENDING, RED, evaluate, is_bugspray_dispatch, render

SHA = "3d7e8aa58" + "0" * 31


def _run(
    suite: int,
    *,
    event: str = "workflow_dispatch",
    path: str = ".github/workflows/stack-e2e.yml",
    title: str = "Bugspray request " + "a" * 64,
) -> dict[str, Any]:
    return {"check_suite_id": suite, "event": event, "path": path, "display_title": title}


def _check(name: str, suite: int, conclusion: str | None = "success", status: str = "completed") -> dict[str, Any]:
    return {"name": name, "check_suite": {"id": suite}, "status": status, "conclusion": conclusion}


def test_a_failed_pr_suite_on_main_leaves_main_green() -> None:
    """The 3d7e8aa shape: main's own CI passed, a PR's Bugspray stack-e2e run failed on the same commit."""
    runs = [_run(1, event="push", path=".github/workflows/ci.yml", title="ci"), _run(2), _run(3)]
    checks = [
        _check("lint", 1),
        _check("test / unit", 1),
        _check("stack-e2e", 2, "failure"),
        _check("registered suites collect", 2, "skipped"),
        _check("stack-e2e", 3, "success"),
    ]
    status = evaluate(SHA, checks, runs)
    assert status.state == GREEN
    assert (status.counted, status.ignored, status.ignored_red) == (2, 3, 1)
    assert "left out 3 checks from Bugspray PR runs (1 red)" in render(status)


def test_main_s_own_failure_is_still_red() -> None:
    runs = [_run(1, event="push", path=".github/workflows/ci.yml", title="ci"), _run(2)]
    checks = [_check("test / integration", 1, "failure"), _check("stack-e2e", 2, "success")]
    status = evaluate(SHA, checks, runs)
    assert status.state == RED
    assert status.red == ["test / integration (failure)"]


def test_running_checks_make_it_pending_and_red_wins() -> None:
    runs = [_run(1, event="push", path=".github/workflows/ci.yml", title="ci")]
    assert evaluate(SHA, [_check("lint", 1, None, "in_progress")], runs).state == PENDING
    both = [_check("lint", 1, None, "in_progress"), _check("typecheck", 1, "timed_out")]
    assert evaluate(SHA, both, runs).state == RED
    assert EXIT_CODES == {GREEN: 0, RED: 1, PENDING: 2}


def test_cancelled_and_neutral_are_not_red() -> None:
    checks = [_check("a", 1, "cancelled"), _check("b", 1, "neutral"), _check("c", 1, "skipped")]
    assert evaluate(SHA, checks, []).state == GREEN


def test_only_a_full_bugspray_match_is_left_out() -> None:
    """Each of the three conditions is needed; a near miss stays counted."""
    assert is_bugspray_dispatch(_run(1))
    assert not is_bugspray_dispatch(_run(1, event="push"))
    assert not is_bugspray_dispatch(_run(1, path=".github/workflows/stack-e2e-full.yml"))
    assert not is_bugspray_dispatch(_run(1, title="Registered suites PR 3317"))
    near_misses = [_run(2, title="manual stack run"), _run(3, path=".github/workflows/stack-e2e-full.yml")]
    checks = [_check("stack-e2e", 2, "failure"), _check("e2e", 3, "failure")]
    status = evaluate(SHA, checks, near_misses)
    assert status.state == RED
    assert status.ignored == 0


def test_checks_from_other_apps_count() -> None:
    """Socket and other app checks have suites no workflow run owns; they still count."""
    checks = [_check("Socket Security: Project Report", 99, "failure")]
    assert evaluate(SHA, checks, [_run(2)]).state == RED
