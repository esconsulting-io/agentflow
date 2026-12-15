"""Pick the rc that has earned stable and the reference rollout that proves it (docs/releasing.md, section 4).

Auto promote (`.github/workflows/auto-promote.yml`) runs this every three hours on weekdays. It reads Core's releases
and the reference deployment's dev-next rollouts and, when an rc qualifies, prints the inputs for a stable Release
cut. Release cut's own promotion check (`evidence.py promote`) still refuses anything without passed rehearsal and
full e2e evidence.

An rc qualifies when:

- it is newer than the latest stable and its X.Y.Z has no stable yet;
- the reference deployment's dev-next has run it, or a later build that contains its commit, for one working day
  without interruption. The day starts at the first successful dev-next deploy of such a build. A failed deploy, or a
  deploy of a build that does not contain the rc, restarts it; a rollout that never reached the deploy step does not
  count either way;
- the full composed-app Dev Next E2E suite, which the reference deployment runs after every dev-next deploy
  (`dev-next-e2e.yml` in REFERENCE_SUITE_REPOSITORY), passed at least once during that day and never failed in it.
  A failed suite restarts the day like a failed deploy; a suite still running holds the decision;
- no dev-next rollout or E2E suite is still running, and no Release cut is running. A run GitHub has kept queued for
  longer than STALE_QUEUED without ever starting is reported and ignored: GitHub can leave a dispatched run queued with
  no jobs for good, and it cannot be cancelled;
- no earlier stable Release cut of this rc failed. That needs a person, so the run fails instead of retrying every run,
  unless a newer rc is already on dev-next: it supersedes the failed one, so the run waits for it instead of failing.

When GitHub's API refuses a read (rate limit or server error), the run is skipped with a warning and nothing is
promoted: the next scheduled run decides instead. The API budget is shared by every workflow in the repository.

When several rcs qualify, the newest wins: an older one it supersedes is never promoted on its own.

    python scripts/release/auto_promote.py --github-output "$GITHUB_OUTPUT"

The reference deployment is configured, not named here: REFERENCE_ROLLOUT_REPOSITORY is the repository whose
publish-image.yml deploys dev-next, REFERENCE_SUITE_REPOSITORY the one whose dev-next-e2e.yml tests it. GH_TOKEN reads
this repository; REFERENCE_TOKEN reads the rollouts (Actions and Contents read) and the E2E runs (Actions read). If it
cannot read the E2E runs, nothing is promoted and the run fails.
"""

import argparse
import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
import re
import subprocess
import sys
from typing import Any

from scripts.release.evidence import SOAK_WORKING_DAYS, working_days
from scripts.release.next_version import Release, parse_release

REPOSITORY = "esconsulting-io/agentflow"
ROLLOUT_REPOSITORY_ENV = "REFERENCE_ROLLOUT_REPOSITORY"
ROLLOUT_WORKFLOW = "publish-image.yml"
ROLLOUT_TOKEN_ENV = "REFERENCE_TOKEN"
DEPLOY_STEP = "Trigger and monitor dev-next deploy"
SUITE_REPOSITORY_ENV = "REFERENCE_SUITE_REPOSITORY"
SUITE_WORKFLOW = "dev-next-e2e.yml"
# The job that dispatches the suite and fails when it fails; skipped when the deploy was not a verified dev-next one.
SUITE_JOB = "e2e"
LOCK_FILE = "agentflow-package.lock"
# A Release cut queued this long without starting is a stuck dispatch, not a cut waiting for its turn.
STALE_QUEUED = timedelta(hours=6)


class PromotionBlocked(RuntimeError):
    """A person has to look before anything is promoted; the message says why."""


class GitHubUnavailable(RuntimeError):
    """GitHub's API refused a read for a reason that passes (rate limit, server error): try again next run."""


@dataclass(frozen=True)
class Rollout:
    """One reference deployment main build: whether it deployed dev-next, and which Core version it pinned."""

    url: str
    created_at: datetime
    deploy: str  # success, failure, skipped or pending
    core_version: str


@dataclass(frozen=True)
class Suite:
    """One full Dev Next E2E suite, run after a dev-next deploy: success, failure or pending."""

    url: str
    created_at: datetime
    result: str


@dataclass(frozen=True)
class Decision:
    rc_tag: str | None
    soak_evidence: str | None
    reasons: tuple[str, ...]


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def candidates(published: list[dict[str, Any]]) -> list[tuple[Release, dict[str, Any]]]:
    """Published rcs newer than the latest stable whose X.Y.Z has no stable, newest first."""
    parsed = [(release, item) for item in published if (release := parse_release(item["tag_name"])) is not None]
    stables = [release for release, _ in parsed if release.channel == "stable"]
    latest_stable = max(stables, default=None)
    stable_bases = {release.base for release in stables}
    eligible = [
        (release, item)
        for release, item in parsed
        if release.channel == "rc"
        and not item.get("draft")
        and release.base not in stable_bases
        and (latest_stable is None or release > latest_stable)
    ]
    return sorted(eligible, key=lambda pair: pair[0], reverse=True)


def soak(
    rc: dict[str, Any], rollouts: list[Rollout], suites: list[Suite], contains: Callable[[str], bool], now: datetime
) -> tuple[str | None, str, bool]:
    """The dev-next rollout that proves the rc's day, or None and why not; and whether its day has started."""
    published = _timestamp(rc["published_at"])
    start: datetime | None = None
    evidence: str | None = None
    tested: str | None = None
    reset = "dev-next is not running it, or a later build containing it, after its last failed deploy"
    # A suite runs after the deploy that triggered it, so at equal times the rollout comes first.
    events = sorted(
        [(item.created_at, 0, item) for item in rollouts] + [(item.created_at, 1, item) for item in suites],
        key=lambda event: event[:2],
    )
    for created_at, _, item in events:
        if created_at < published:
            continue
        if isinstance(item, Suite):
            if item.result == "pending":
                return None, f"a dev-next E2E suite is still running ({item.url})", False
            if start is None:
                continue
            if item.result == "success":
                tested = item.url
            else:
                # The app on dev-next failed its suite: the day starts again at the next good deploy.
                start = evidence = tested = None
                reset = f"the dev-next E2E suite failed ({item.url}); its day restarts at the next good deploy"
            continue
        if item.deploy == "skipped":
            continue
        if item.deploy == "pending":
            return None, f"a dev-next rollout is still running ({item.url})", False
        if item.deploy == "success" and contains(item.core_version):
            if start is None:
                start = item.created_at
            evidence = item.url
        else:
            # A failed deploy, or dev-next moved to a build without the rc: the day starts again.
            start = evidence = tested = None
            reset = "dev-next is not running it, or a later build containing it, after its last failed deploy"
    if start is None or evidence is None:
        return None, reset, False
    soaked = working_days(start, now)
    if soaked < SOAK_WORKING_DAYS:
        return None, f"{soaked:.2f} of {SOAK_WORKING_DAYS:g} working day on dev-next since {start.isoformat()}", True
    if tested is None:
        return (
            None,
            f"{soaked:.2f} working days on dev-next, but no Dev Next E2E suite has passed since {start.isoformat()}",
            True,
        )
    return evidence, f"{soaked:.2f} working days on dev-next since {start.isoformat()}; E2E passed ({tested})", True


def decide(
    *,
    published: list[dict[str, Any]],
    rollouts: list[Rollout],
    suites: list[Suite],
    contains: Callable[[str, str], bool],
    cut_runs: list[dict[str, Any]],
    now: datetime,
) -> Decision:
    """Which rc to promote now, if any. Raises PromotionBlocked when a person has to look first."""
    reasons: list[str] = []
    running = []
    for run in cut_runs:
        if run.get("status") == "completed":
            continue
        if (
            run.get("status") == "queued"
            and run.get("updated_at")
            and now - _timestamp(run["updated_at"]) > STALE_QUEUED
        ):
            reasons.append(
                f"ignoring a Release cut queued since {run['updated_at']} that never started ({run['html_url']})"
            )
            continue
        running.append(run)
    if running:
        return Decision(None, None, (*reasons, f"a Release cut is running ({running[0]['html_url']})"))
    newer_on_dev_next: str | None = None
    for release, item in candidates(published):
        evidence, why, started = soak(
            item, rollouts, suites, lambda version, tag=release.tag: contains(tag, version), now
        )
        reasons.append(f"{release.tag}: {why}")
        if evidence is None:
            if started and newer_on_dev_next is None:
                newer_on_dev_next = release.tag
            continue
        failed = [
            run
            for run in cut_runs
            if run.get("display_title") == f"Release cut stable {release.tag}" and run.get("conclusion") != "success"
        ]
        if failed and newer_on_dev_next:
            # The newer rc carries this one's commit and gets its own cut once it has soaked; no person is needed yet,
            # and an older rc must not be promoted past it either.
            reasons.append(
                f"{release.tag}: its stable Release cut did not succeed ({failed[0]['html_url']}); "
                f"waiting for {newer_on_dev_next}, which supersedes it"
            )
            return Decision(None, None, tuple(reasons))
        if failed:
            raise PromotionBlocked(
                f"An earlier stable Release cut of {release.tag} did not succeed ({failed[0]['html_url']}). "
                "Fix it or promote by hand; Auto promote will not retry it."
            )
        return Decision(release.tag, evidence, tuple(reasons))
    if not reasons:
        reasons.append("no rc is newer than the latest stable")
    return Decision(None, None, tuple(reasons))


def _gh(args: list[str], token: str | None = None) -> Any:
    env = dict(os.environ, **({"GH_TOKEN": token} if token else {}))
    result = subprocess.run(["gh", "api", *args], text=True, env=env, capture_output=True, check=False)
    if result.returncode:
        sys.stderr.write(result.stderr)
        if "rate limit" in result.stderr.lower() or re.search(r"HTTP 5\d\d", result.stderr):
            raise GitHubUnavailable(result.stderr.strip())
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def _deploy_result(run: dict[str, Any], token: str) -> str:
    if run["status"] != "completed":
        return "pending"
    jobs = _gh([f"repos/{os.environ[ROLLOUT_REPOSITORY_ENV]}/actions/runs/{run['id']}/jobs?per_page=100"], token)[
        "jobs"
    ]
    steps = [step for job in jobs for step in job.get("steps", []) if step["name"] == DEPLOY_STEP]
    if not steps or all(step["conclusion"] in ("skipped", None) for step in steps):
        return "skipped"
    return "success" if all(step["conclusion"] == "success" for step in steps) else "failure"


def _rollouts(since: str, token: str) -> list[Rollout]:
    runs = _gh(
        [
            f"repos/{os.environ[ROLLOUT_REPOSITORY_ENV]}/actions/workflows/{ROLLOUT_WORKFLOW}/runs"
            f"?branch=main&event=push&created=>={since}&per_page=100"
        ],
        token,
    )["workflow_runs"]
    rollouts = []
    for run in runs:
        lock = _gh([f"repos/{os.environ[ROLLOUT_REPOSITORY_ENV]}/contents/{LOCK_FILE}?ref={run['head_sha']}"], token)
        rollouts.append(
            Rollout(
                url=run["html_url"],
                created_at=_timestamp(run["created_at"]),
                deploy=_deploy_result(run, token),
                core_version=base64.b64decode(lock["content"]).decode().strip(),
            )
        )
    return rollouts


def _suites(since: str, token: str) -> list[Suite]:
    repository = os.environ[SUITE_REPOSITORY_ENV]
    path = f"repos/{repository}/actions/workflows/{SUITE_WORKFLOW}/runs?branch=dev&created=>={since}&per_page=100"
    try:
        runs = _gh([path], token)["workflow_runs"]
    except subprocess.CalledProcessError as error:
        if re.search(r"HTTP 40[134]", error.stderr or ""):
            raise PromotionBlocked(
                f"{ROLLOUT_TOKEN_ENV} cannot read {repository}'s {SUITE_WORKFLOW} runs, so the Dev Next E2E results "
                f"are unknown. Give that token Actions: read on {repository}."
            ) from None
        raise
    suites = []
    for run in runs:
        jobs = _gh([f"repos/{repository}/actions/runs/{run['id']}/jobs?per_page=100"], token)["jobs"]
        job = next((item for item in jobs if item["name"] == SUITE_JOB), None)
        if job is not None and job.get("conclusion") == "skipped":
            continue  # not a verified dev-next deploy: no suite ran
        if run["status"] != "completed" or (job is not None and job["status"] != "completed"):
            result = "pending"
        elif job is None or job.get("conclusion") in (None, "cancelled"):
            continue  # cancelled or never reached the suite: proves nothing either way
        else:
            result = "success" if job["conclusion"] == "success" else "failure"
        suites.append(Suite(url=run["html_url"], created_at=_timestamp(run["created_at"]), result=result))
    return suites


def _contains(repository: str) -> Callable[[str, str], bool]:
    cache: dict[tuple[str, str], bool] = {}

    def contains(rc_tag: str, version: str) -> bool:
        if (rc_tag, version) not in cache:
            try:
                status = _gh([f"repos/{repository}/compare/{rc_tag}...v{version}", "--jq", "{status}"])["status"]
            except subprocess.CalledProcessError as error:
                if "HTTP 404" not in (error.stderr or ""):
                    raise
                status = "unknown"  # not a Core release tag (a preview, say): it proves nothing
            cache[(rc_tag, version)] = status in ("ahead", "identical")
        return cache[(rc_tag, version)]

    return contains


def _decision(repository: str, rollout_token: str) -> Decision:
    published = [
        item
        for item in _gh([f"repos/{repository}/releases?per_page=100"])
        if not item.get("draft") and item.get("published_at")
    ]
    pending = candidates(published)
    since = min(item["published_at"] for _, item in pending)[:10] if pending else ""
    rollouts = _rollouts(since, rollout_token) if pending else []
    suites = _suites(since, rollout_token) if pending else []
    cut_runs = _gh([f"repos/{repository}/actions/workflows/release-cut.yml/runs?per_page=50"])["workflow_runs"]
    return decide(
        published=published,
        rollouts=rollouts,
        suites=suites,
        contains=_contains(repository),
        cut_runs=cut_runs,
        now=datetime.now(UTC),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--github-output")
    args = parser.parse_args()
    missing = [
        name for name in (ROLLOUT_TOKEN_ENV, ROLLOUT_REPOSITORY_ENV, SUITE_REPOSITORY_ENV) if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(f"{', '.join(missing)} not set: Auto promote cannot see dev-next, so it promotes nothing.")
    rollout_token = os.environ[ROLLOUT_TOKEN_ENV]

    try:
        decision = _decision(args.repository, rollout_token)
    except PromotionBlocked as blocked:
        raise SystemExit(f"::error::{blocked}") from None
    except GitHubUnavailable as unavailable:
        # Promoting a run later costs nothing; a red run every time CI exhausts the shared budget hides real failures.
        print(f"::warning::GitHub API unavailable, no decision this run: {unavailable}")
        decision = Decision(None, None, ("skipped this run: GitHub's API refused a read (see the warning)",))

    for reason in decision.reasons:
        print(reason)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as output:
            output.write(f"rc_tag={decision.rc_tag or ''}\nsoak_evidence={decision.soak_evidence or ''}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            verdict = f"Promoting **{decision.rc_tag}**" if decision.rc_tag else "Nothing to promote"
            handle.write(f"## {verdict}\n\n" + "".join(f"- {reason}\n" for reason in decision.reasons))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
