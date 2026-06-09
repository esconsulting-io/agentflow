# Code Reviewer

Code Reviewer is the automated PR reviewer configured in `.github/workflows/code-reviewer.yml`.

## Behavior

- Runs on PR open, reopen, synchronize, and ready-for-review events through `pull_request`.
- Skips draft PRs.
- Runs the pinned fork action `esconsulting-io/code-reviewer@103e21aa98d2722cd1c0aa4012d40b4867afcc89`.
- Checks out repository history with `fetch-depth: 0` and `persist-credentials: false`.
- Passes the pull request base and head SHAs explicitly to the action.
- Posts one sticky top-level pull request summary comment.
- Does not post inline comments and does not auto-approve or merge pull requests.
- Uploads `.review` output as the `code-reviewer-dry-run` workflow artifact.
- Uses a hard per-review cost cap of `$0.25`.

## Required GitHub Configuration

Configure `OPENROUTER_API_KEY` as a repository or organization Actions secret available to this workflow. The
workflow passes `${{ secrets.OPENROUTER_API_KEY }}` to the action as `openrouter_api_key`.

The workflow grants `contents: read`, `issues: write`, and `pull-requests: write` so the action can read the diff and
create or update the sticky pull request summary comment.

## Manual Run

Open the pull request's `Code Reviewer` workflow run in GitHub Actions and select `Re-run jobs`. The pinned fork action
only posts sticky PR comments for `pull_request` events, so the workflow intentionally does not expose a separate
`workflow_dispatch` path.
