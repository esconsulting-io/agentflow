# Synclinator PR Reviewer

Synclinator is the automated PR reviewer configured in `.github/workflows/synclinator.yml`.

## Behavior

- Runs on PR open, reopen, synchronize, and ready-for-review events through `pull_request_target`; it can also run
  manually through `workflow_dispatch` with a required pull request number input.
- Skips draft PRs on automatic pull request events.
- Delegates review execution to the shared reusable workflow
  `SynclyUS/actions/.github/workflows/synclinator.yml@main`.
- Passes `pr_number` and `trusted_checkout_ref` to the shared workflow. The trusted checkout ref is the PR base SHA
  for pull request events and the current workflow SHA for manual runs.
- Uses `secrets: inherit` so the shared workflow receives repository and environment secrets available to this
  workflow.
- Local Synclinator prompt and Bash scripts were removed from this repository. Review prompting, scoring, comment
  rendering, and approval behavior now live in the shared action repository.

## Required GitHub Configuration

The repository workflow only defines trigger policy, permissions, concurrency, and inputs for the shared workflow.
Configure the variables and secrets required by `SynclyUS/actions/.github/workflows/synclinator.yml@main` at the
repository, organization, or environment level.

## Manual Run

1. Open the `Synclinator Review` workflow in GitHub Actions.
2. Select `Run workflow`.
3. Enter the pull request number in `pr_number`.
4. Start the run.
