"""Auto promote picks the newest rc that ran one uninterrupted working day on Syncly dev-next, and nothing else."""

from datetime import UTC, datetime
import subprocess
import unittest
from unittest import mock

from scripts.release import auto_promote
from scripts.release.auto_promote import GitHubUnavailable, PromotionBlocked, Rollout, candidates, decide

# Thursday 2026-12-03 .. Tuesday 2026-12-08.
RELEASES = [
    {"tag_name": "v0.3.0rc1", "published_at": "2026-12-01T13:00:00Z"},
    {"tag_name": "v0.4.0rc1", "published_at": "2026-12-03T13:00:00Z"},
    {"tag_name": "v0.4.0", "published_at": "2026-12-04T21:00:00Z"},
    {"tag_name": "v0.5.0rc1", "published_at": "2026-12-04T14:00:00Z"},
    {"tag_name": "v0.6.0.dev1", "published_at": "2026-12-04T15:00:00Z"},
    {"tag_name": "v0.6.0rc1", "published_at": "2026-12-04T16:00:00Z"},
    {"tag_name": "v0.7.0rc1", "published_at": "2026-12-07T13:00:00Z", "draft": True},
]
# Which Core versions contain which rc's commit.
CONTAINS = {
    "v0.5.0rc1": {"0.5.0rc1", "0.6.0rc1", "0.7.0.dev2", "0.7.0.dev3"},
    "v0.6.0rc1": {"0.6.0rc1", "0.7.0.dev2", "0.7.0.dev3"},
}


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _rollout(created: str, version: str, deploy: str = "success", run: int = 1) -> Rollout:
    return Rollout(
        f"https://github.com/SynclyUS/agentflow-extensions/actions/runs/{run}", _at(created), deploy, version
    )


def _decide(rollouts: list[Rollout], now: str, cut_runs: list[dict] | None = None):
    return decide(
        published=RELEASES,
        rollouts=rollouts,
        contains=lambda tag, version: version in CONTAINS.get(tag, set()),
        cut_runs=cut_runs or [],
        now=_at(now),
    )


class CandidatesTest(unittest.TestCase):
    def test_only_published_rcs_newer_than_the_latest_stable(self) -> None:
        self.assertEqual([release.tag for release, _ in candidates(RELEASES)], ["v0.6.0rc1", "v0.5.0rc1"])

    def test_an_rc_whose_version_is_already_stable_is_not_a_candidate(self) -> None:
        self.assertEqual(candidates([*RELEASES, {"tag_name": "v0.6.0", "published_at": "2026-12-05T00:00:00Z"}]), [])


class DecideTest(unittest.TestCase):
    def test_the_newest_rc_after_one_working_day_on_dev_next(self) -> None:
        rollouts = [
            _rollout("2026-12-04T17:00:00Z", "0.6.0rc1", run=1),
            _rollout("2026-12-07T10:00:00Z", "0.6.0rc1", run=2),
        ]
        decision = _decide(rollouts, now="2026-12-07T18:00:00Z")
        self.assertEqual(decision.rc_tag, "v0.6.0rc1")
        self.assertEqual(decision.soak_evidence, rollouts[1].url)

    def test_the_weekend_does_not_count(self) -> None:
        decision = _decide([_rollout("2026-12-04T17:00:00Z", "0.6.0rc1")], now="2026-12-07T12:00:00Z")
        self.assertIsNone(decision.rc_tag)
        self.assertIn("0.79 of 1 working day", decision.reasons[0])

    def test_a_later_build_containing_the_rc_keeps_the_day_going(self) -> None:
        rollouts = [_rollout("2026-12-04T17:00:00Z", "0.6.0rc1"), _rollout("2026-12-07T09:00:00Z", "0.7.0.dev3", run=2)]
        self.assertEqual(_decide(rollouts, now="2026-12-07T18:00:00Z").soak_evidence, rollouts[1].url)

    def test_a_failed_deploy_restarts_the_day(self) -> None:
        rollouts = [
            _rollout("2026-12-04T17:00:00Z", "0.6.0rc1", run=1),
            _rollout("2026-12-04T22:00:00Z", "0.7.0.dev2", deploy="failure", run=2),
            _rollout("2026-12-05T00:15:00Z", "0.7.0.dev3", run=3),
        ]
        # The day restarts at the Saturday deploy, so it counts from Monday 00:00.
        self.assertIsNone(_decide(rollouts, now="2026-12-07T18:00:00Z").rc_tag)
        self.assertEqual(_decide(rollouts, now="2026-12-08T00:30:00Z").soak_evidence, rollouts[2].url)

    def test_moving_dev_next_to_a_build_without_the_rc_restarts_the_day(self) -> None:
        rollouts = [_rollout("2026-12-04T17:00:00Z", "0.6.0rc1"), _rollout("2026-12-07T09:00:00Z", "0.4.0", run=2)]
        self.assertIsNone(_decide(rollouts, now="2026-12-08T18:00:00Z").rc_tag)

    def test_a_build_that_never_deployed_is_ignored(self) -> None:
        rollouts = [
            _rollout("2026-12-04T17:00:00Z", "0.6.0rc1"),
            _rollout("2026-12-07T09:00:00Z", "0.4.0", "skipped", 2),
        ]
        self.assertEqual(_decide(rollouts, now="2026-12-07T18:00:00Z").soak_evidence, rollouts[0].url)

    def test_waits_while_a_rollout_is_running(self) -> None:
        rollouts = [
            _rollout("2026-12-04T17:00:00Z", "0.6.0rc1"),
            _rollout("2026-12-07T17:00:00Z", "0.6.0rc1", "pending", 2),
        ]
        self.assertIsNone(_decide(rollouts, now="2026-12-07T18:00:00Z").rc_tag)

    def test_an_older_rc_qualifies_when_the_newest_has_not_run_yet(self) -> None:
        rollouts = [_rollout("2026-12-04T15:00:00Z", "0.5.0rc1")]
        self.assertEqual(_decide(rollouts, now="2026-12-07T18:00:00Z").rc_tag, "v0.5.0rc1")

    def test_waits_while_a_release_cut_runs(self) -> None:
        running = [{"status": "in_progress", "html_url": "https://github.com/x/y/actions/runs/9"}]
        rollouts = [_rollout("2026-12-04T17:00:00Z", "0.6.0rc1")]
        self.assertIsNone(_decide(rollouts, now="2026-12-08T18:00:00Z", cut_runs=running).rc_tag)

    def test_waits_while_a_release_cut_is_queued_for_its_turn(self) -> None:
        queued = [
            {
                "status": "queued",
                "updated_at": "2026-12-08T16:00:00Z",
                "html_url": "https://github.com/x/y/actions/runs/9",
            }
        ]
        rollouts = [_rollout("2026-12-04T17:00:00Z", "0.6.0rc1")]
        self.assertIsNone(_decide(rollouts, now="2026-12-08T18:00:00Z", cut_runs=queued).rc_tag)

    def test_waits_while_a_release_cut_waits_for_approval(self) -> None:
        waiting = [
            {
                "status": "waiting",
                "updated_at": "2026-12-07T10:00:00Z",
                "html_url": "https://github.com/x/y/actions/runs/9",
            }
        ]
        rollouts = [_rollout("2026-12-04T17:00:00Z", "0.6.0rc1")]
        self.assertIsNone(_decide(rollouts, now="2026-12-08T18:00:00Z", cut_runs=waiting).rc_tag)

    def test_a_release_cut_stuck_in_queued_is_reported_and_ignored(self) -> None:
        stuck = [
            {
                "status": "queued",
                "updated_at": "2026-12-07T19:11:44Z",
                "html_url": "https://github.com/x/y/actions/runs/9",
            }
        ]
        rollouts = [_rollout("2026-12-04T17:00:00Z", "0.6.0rc1")]
        decision = _decide(rollouts, now="2026-12-08T18:00:00Z", cut_runs=stuck)
        self.assertEqual(decision.rc_tag, "v0.6.0rc1")
        self.assertIn("never started", decision.reasons[0])

    def test_a_failed_promotion_of_the_rc_needs_a_person(self) -> None:
        failed = [
            {
                "status": "completed",
                "conclusion": "failure",
                "display_title": "Release cut stable v0.6.0rc1",
                "html_url": "https://github.com/x/y/actions/runs/9",
            }
        ]
        with self.assertRaises(PromotionBlocked):
            _decide([_rollout("2026-12-04T17:00:00Z", "0.6.0rc1")], now="2026-12-08T18:00:00Z", cut_runs=failed)

    def test_a_failed_promotion_superseded_by_a_newer_rc_on_dev_next_waits_for_it(self) -> None:
        failed = [
            {
                "status": "completed",
                "conclusion": "failure",
                "display_title": "Release cut stable v0.5.0rc1",
                "html_url": "https://github.com/x/y/actions/runs/9",
            }
        ]
        # v0.5.0rc1 has its day; v0.6.0rc1, which contains it, is on dev-next but has not finished its day.
        rollouts = [
            _rollout("2026-12-04T15:00:00Z", "0.5.0rc1", run=1),
            _rollout("2026-12-08T10:00:00Z", "0.6.0rc1", run=2),
        ]
        decision = _decide(rollouts, now="2026-12-08T18:00:00Z", cut_runs=failed)
        self.assertIsNone(decision.rc_tag)
        self.assertIn("waiting for v0.6.0rc1", decision.reasons[-1])

    def test_a_failed_promotion_still_needs_a_person_when_no_newer_rc_is_on_dev_next(self) -> None:
        failed = [
            {
                "status": "completed",
                "conclusion": "failure",
                "display_title": "Release cut stable v0.5.0rc1",
                "html_url": "https://github.com/x/y/actions/runs/9",
            }
        ]
        with self.assertRaises(PromotionBlocked):
            _decide([_rollout("2026-12-04T15:00:00Z", "0.5.0rc1")], now="2026-12-08T18:00:00Z", cut_runs=failed)


def _failed(stderr: str) -> mock.Mock:
    return mock.Mock(returncode=1, stdout="", stderr=stderr, args=["gh", "api"])


class GitHubReadsTest(unittest.TestCase):
    def test_a_rate_limit_is_unavailable_not_a_failure(self) -> None:
        with (
            mock.patch.object(subprocess, "run", return_value=_failed("gh: API rate limit exceeded (HTTP 403)")),
            self.assertRaises(GitHubUnavailable),
        ):
            auto_promote._gh(["repos/x/y/releases"])

    def test_a_server_error_is_unavailable(self) -> None:
        with (
            mock.patch.object(subprocess, "run", return_value=_failed("gh: Bad Gateway (HTTP 502)")),
            self.assertRaises(GitHubUnavailable),
        ):
            auto_promote._gh(["repos/x/y/releases"])

    def test_a_missing_tag_proves_nothing(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=_failed("gh: Not Found (HTTP 404)")):
            self.assertFalse(auto_promote._contains("x/y")("v0.6.0rc1", "0.0.0-preview"))

    def test_a_rate_limited_compare_does_not_restart_the_day(self) -> None:
        with (
            mock.patch.object(subprocess, "run", return_value=_failed("gh: API rate limit exceeded (HTTP 403)")),
            self.assertRaises(GitHubUnavailable),
        ):
            auto_promote._contains("x/y")("v0.6.0rc1", "0.7.0.dev3")

    def test_an_unavailable_hour_promotes_nothing_and_passes(self) -> None:
        with (
            mock.patch.dict("os.environ", {auto_promote.ROLLOUT_TOKEN_ENV: "t", "GITHUB_STEP_SUMMARY": ""}),
            mock.patch("sys.argv", ["auto_promote"]),
            mock.patch.object(auto_promote, "_decision", side_effect=GitHubUnavailable("rate limit")),
            mock.patch("builtins.print") as printed,
        ):
            auto_promote.main()
        self.assertIn("::warning::", printed.call_args_list[0].args[0])


if __name__ == "__main__":
    unittest.main()
