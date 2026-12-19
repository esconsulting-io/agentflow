"""The `test` check passes without tests only when every test job found no change in the same commits."""

from pathlib import Path

import pytest

from scripts.ci_test_decision import skip, tests_needed as decide

HEAD = "h" * 40
JOBS = ("unit", "integration-1", "integration-2")


def skipped(artifacts: Path, *jobs: str, base: str = "b" * 40) -> None:
    for job in jobs:
        shards = None if job == "unit" else len(JOBS) - 1
        skip(artifacts / f"ci-test-skipped-{job}", base=base, head=HEAD, shards=shards)


def ran(artifacts: Path, *jobs: str) -> None:
    for job in jobs:
        (artifacts / f"ci-test-reports-{job}").mkdir(parents=True)


def test_no_tests_are_needed_when_every_job_skipped(tmp_path):
    skipped(tmp_path, *JOBS)
    assert decide(tmp_path, head=HEAD) is False


def test_tests_are_needed_when_every_job_ran_them(tmp_path):
    ran(tmp_path, *JOBS)
    assert decide(tmp_path, head=HEAD) is True


def test_missing_artifacts_never_count_as_nothing_to_test(tmp_path):
    assert decide(tmp_path / "download-failed", head=HEAD) is True


@pytest.mark.parametrize("odd_one", JOBS)
def test_one_job_that_decides_differently_fails_the_check(tmp_path, odd_one):
    others = [job for job in JOBS if job != odd_one]
    skipped(tmp_path / "one-skipped", odd_one)
    ran(tmp_path / "one-skipped", *others)
    skipped(tmp_path / "one-ran", *others)
    ran(tmp_path / "one-ran", odd_one)

    for artifacts in ("one-skipped", "one-ran"):
        with pytest.raises(ValueError, match="The test jobs disagree"):
            decide(tmp_path / artifacts, head=HEAD)


@pytest.mark.parametrize("silent", JOBS)
def test_a_job_that_left_nothing_fails_the_check(tmp_path, silent):
    skipped(tmp_path, *(job for job in JOBS if job != silent))
    with pytest.raises(ValueError, match=f"No report and no decision from {silent}"):
        decide(tmp_path, head=HEAD)


def test_jobs_that_compared_different_commits_fail_the_check(tmp_path):
    skipped(tmp_path, "unit", "integration-1")
    skipped(tmp_path, "integration-2", base="c" * 40)
    with pytest.raises(ValueError, match="did not all compare"):
        decide(tmp_path, head=HEAD)
