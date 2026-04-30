# Synclinator PR Reviewer

Synclinator is the automated PR reviewer configured in `.github/workflows/synclinator.yml`.

## Behavior

- Runs on PR open, reopen, synchronize, and ready-for-review events through `pull_request_target`; it can also run
  manually through `workflow_dispatch` with a required pull request number input.
- Checks out the trusted workflow revision, then fetches the PR base and head as git data for review.
- Uses `.github/prompts/synclinator.md` as the reviewer prompt.
- Runs through Bash scripts under `scripts/github/`; no Python code or repo test suite is required for this automation.
- Builds a deterministic review manifest before the model call, including risk categories, changed-line counts,
  changed tests/docs, migration/workflow/auth/LLM/API signals, and possible secret-looking added lines.
- Sends risk-ranked changed-file context instead of blindly filling context in path order.
- Reviews the PR diff from the current merge base to the PR head and includes the previous Synclinator comment as
  prior state.
- Stores compact hidden review state in the Synclinator comment, including the reviewed head SHA, full review base,
  normalized findings, and unresolved Critical/Warning findings.
- On later runs for the same base, reviews only `previous_reviewed_head..current_head` when the previous reviewed head
  is an ancestor of the current PR head.
- Falls back to a full `merge-base..current-head` review when the base changes, the PR is force-pushed in a way that
  invalidates the previous head, or prior state is missing/corrupt.
- Reuses the previous normalized result without calling the model when the PR head has not changed.
- Updates one existing Synclinator PR comment instead of creating a new comment on every commit.
- Renders the PR comment with a compact score/findings table, severity icons, horizontal section dividers,
  collapsible severity sections, inline file/line locations, and best-effort impacted-code snippets with fenced-code
  languages inferred from each file path.
- Falls back to a score-3 manual-review result when the model response cannot be normalized into the expected review
  schema.
- Downgrades low-confidence Warning output to Suggestion so speculative findings do not prevent automatic approval.
- Treats the model score as a proposal, then applies deterministic score ceilings for Critical findings, possible
  secrets, high-confidence or repeated Warnings, model-response fallback handling, large PRs, elevated-risk files
  without tests, and truncated review context.
- Fails the workflow when Critical findings are present, which blocks merging when required checks are enforced.
- Does not fail the workflow for Warning findings, but also does not auto-approve while warnings exist.
- Auto-approves only when all of these are true:
  - final deterministic score is at least 4.0 out of 5
  - Critical finding count is zero
  - Warning finding count is zero
  - full-PR non-test, non-markdown changed line count is below 500
- Comments that manual approval is required when the full-PR non-test, non-markdown changed line count is 500 or
  higher.

## Required GitHub Configuration

Set these repository or environment values before enabling the workflow as a required check:

| Name | Type | Purpose |
|---|---|---|
| `SYNCLINATOR_CHAT_COMPLETIONS_URL` | variable | Full OpenAI-compatible chat completions URL. |
| `SYNCLINATOR_MODEL` | variable | Model name sent to the configured endpoint. |
| `SYNCLINATOR_PROVIDER_API_KEY` | secret | Provider API key sent as the request bearer token for direct provider endpoints. For Cloudflare AI Gateway, used only when `SYNCLINATOR_CF_AIG_BYOK_ALIAS` is unset. |
| `SYNCLINATOR_CF_AIG_TOKEN` | secret | Optional Cloudflare AI Gateway token sent via `cf-aig-authorization`. Ignored for direct provider endpoints. |
| `SYNCLINATOR_CF_AIG_BYOK_ALIAS` | variable | Optional Cloudflare AI Gateway BYOK key alias, for example `default`. Ignored for direct provider endpoints. |

For direct OpenRouter, use:

```text
https://openrouter.ai/api/v1/chat/completions
```

Then set:

```text
SYNCLINATOR_MODEL=deepseek/deepseek-v3.2
```

For organization-wide configuration restricted to this repo:

```bash
gh variable set SYNCLINATOR_CHAT_COMPLETIONS_URL --org SynclyUS --repos agentflow --body 'https://openrouter.ai/api/v1/chat/completions'
gh variable set SYNCLINATOR_MODEL --org SynclyUS --repos agentflow --body 'deepseek/deepseek-v3.2'
gh secret set SYNCLINATOR_PROVIDER_API_KEY --org SynclyUS --repos agentflow --body "$OPENROUTER_API_KEY"
```

For Cloudflare AI Gateway with OpenRouter BYOK, use the native OpenRouter endpoint:

```text
https://gateway.ai.cloudflare.com/v1/<account_id>/<gateway_id>/openrouter/v1/chat/completions
```

Then set the model to an OpenRouter model id, for example:

```text
deepseek/deepseek-v3.2
```

## Manual Run

1. Open the `Synclinator Review` workflow in GitHub Actions.
2. Select `Run workflow`.
3. Enter the pull request number in `pr_number`.
4. Start the run. Synclinator updates its existing PR comment when one already exists.

## Review Blocks

Synclinator comments are intentionally structured into three severity blocks:

- Critical: merge-blocking issues. These fail the workflow and should be treated as required remediation before merge.
- Warning: issues that should be fixed before merging. These do not fail the workflow, but prevent automatic approval.
- Suggestion: nice-to-have improvements. These do not block merging or automatic approval.

Each visible finding includes evidence, impacted code when the referenced file/line can be resolved, impact,
recommendation, and an inline location. Category, confidence, and blocking metadata stay in the hidden state payload
and are not shown in the rendered finding block.

The visible review comment keeps the top table to only two rows: score and finding counts. Detailed review metadata is
collapsed so the main review stays readable on GitHub. The score row includes the approval decision so large or risky
PRs can clearly say that manual approval is required without adding more top-level table rows.

## Scoring

Synclinator separates the model-proposed score from the final deterministic score. The model proposes a 1-5 score based
on the review findings, then the action applies these ceilings:

| Condition | Final score ceiling |
|---|---:|
| Critical findings, or possible secret-looking added lines | 1 |
| High-confidence Warning findings, or three or more Warnings | 2 |
| Any Warning finding | 3 |
| Model response required fallback normalization | 3 |
| Full PR has 500 or more non-test, non-markdown changed lines | 3 |
| Elevated-risk files changed without test files in the full PR | 3 |
| Review context was truncated | 3 |

Final approval is separate from the score. The comment shows one of:

- `Auto-approved`
- `Manual approval required`
- `Manual approval required (500+ reviewable lines)`
- `Blocked by Critical findings`

Elevated-risk files are currently files classified as `Security/Auth/Authorization`, `Data/Migrations/Persistence`, or
`API Contracts` in the deterministic manifest.

## Subsequent Commit Handling

Synclinator carries state in the single PR comment rather than creating separate comments per commit. The hidden state
is base64-encoded JSON under the `synclinator-state-v1` marker so the next run can recover the exact previously
reviewed head and normalized findings without scraping visible markdown.

The next run uses this decision table:

| Previous state | Current behavior |
|---|---|
| Previous reviewed head is an ancestor of the current head and the base is unchanged | Review only the new commit range. |
| Previous reviewed head equals the current head and state has a normalized result | Reuse the previous result without a model call. |
| Previous state is missing, corrupt, from another PR, from another base, or no longer on the current branch history | Review the full PR range again. |

Automatic approval still uses the full PR line count and the final carried-forward finding state. Incremental runs can
reduce model context and cost, but they cannot clear unresolved Critical or Warning findings unless the model marks the
stored finding `state_key` as resolved by the new delta.
