# Code Reviewer

Code Reviewer is the automated PR reviewer configured in `.github/workflows/code-reviewer.yml`.

## Behavior

- Runs on PR open, reopen, synchronize, and ready-for-review events through `pull_request`, for every target branch,
  only when the PR branch lives in this repository. Pull requests from forks skip it: the review action and its
  secret are maintainer-only.
- Skips draft PRs.
- Pins the maintainer-owned review action to an immutable commit; upgrades require an explicit workflow change.
- Checks out repository history with `fetch-depth: 0` and `persist-credentials: false`.
- Passes the pull request base and head SHAs explicitly; the action computes the merge-base diff from the local
  checkout, avoiding GitHub's oversized-diff API limit.
- Posts one sticky top-level pull request summary comment.
- Does not post inline comments and does not auto-approve or merge pull requests.
- Uploads `.review/findings.json`, `.review/mira-result.json`, and `.review/summary.md`, including these hidden files, as
  `code-review-<head SHA>-<run attempt>` for seven days, even after a failed review step.
- Uses a hard per-review cost cap of `$2.00` and a repository `.mira.yaml` override allowing file diffs up to
  200,000 characters. Models, retries, timeouts, and other review limits retain the action defaults. The summary
  reports coverage; budget exhaustion or omitted files must not be treated as proof that the entire pull request
  was reviewed.

## Required GitHub Configuration

Configure `OPENROUTER_API_KEY` as a repository or organization Actions secret available to this workflow. The
workflow passes `${{ secrets.OPENROUTER_API_KEY }}` to the action as `openrouter_api_key`.

The workflow grants `contents: read`, `issues: write`, and `pull-requests: write` so the action can read the diff and
create or update the sticky pull request summary comment.

## Manual Run

Open the pull request's `Code Reviewer` workflow run in GitHub Actions and select `Re-run jobs`. The review action
only posts sticky PR comments for `pull_request` events, so the workflow intentionally does not expose a separate
`workflow_dispatch` path.
