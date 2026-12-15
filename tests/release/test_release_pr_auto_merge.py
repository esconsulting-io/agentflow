"""The Release PR merges itself, so an unmerged one cannot block on-demand builds.

next_version.py refuses on-demand builds while the base has an rc, until that rc's Release PR moves main on. When
0.10.0rc1's Release PR sat open for a week, people cut rc2 to rc18 instead and 20 Release PRs piled up (2026-12-08 to
2026-12-14). The release App opens the PR, so CI starts, and enables auto-merge, so it lands once the checks pass.
"""

from pathlib import Path
import re
import unittest

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release-cut.yml"


def release_pr_job() -> str:
    text = WORKFLOW.read_text()
    start = text.index("\n  release-pr:\n")
    following = re.search(r"\n  [a-z][a-z0-9_-]*:\n", text[start + 1 :])
    return text[start : start + 1 + following.start()] if following else text[start:]


class ReleasePrAutoMergeTest(unittest.TestCase):
    def test_the_pr_token_may_merge(self):
        job = release_pr_job()
        token_step = job[job.index("id: pr-token") : job.index("- uses: actions/checkout")]
        self.assertIn("permission-pull-requests: write", token_step)
        self.assertIn("permission-contents: write", token_step)

    def test_the_app_enables_auto_merge_after_opening_the_pr(self):
        job = release_pr_job()
        create = job.index('gh pr create --base main --head "$branch"')
        merge = job.index('GH_TOKEN="$PR_TOKEN" gh pr merge "$url" --auto --squash')
        self.assertLess(create, merge)

    def test_auto_merge_needs_the_app_token_and_can_be_switched_off(self):
        job = release_pr_job()
        self.assertIn("APP_CAN_OPEN_PRS: ${{ steps.pr-token.outputs.token != '' }}", job)
        self.assertIn("AUTO_MERGE: ${{ vars.RELEASE_PR_AUTO_MERGE != 'false' }}", job)
        merge = job.index("gh pr merge")
        self.assertLess(job.index('if [ "$AUTO_MERGE" != true ]'), merge)
        self.assertLess(job.index('elif [ "$APP_CAN_OPEN_PRS" != true ]'), merge)


if __name__ == "__main__":
    unittest.main()
