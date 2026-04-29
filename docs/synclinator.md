# Synclinator PR Reviewer

Synclinator is the automated PR reviewer configured in `.github/workflows/synclinator.yml`.

## Behavior

- Runs manually through `workflow_dispatch` with a required pull request number input.
- Checks out the trusted workflow revision, then fetches the PR base and head as git data for review.
- Uses `.github/prompts/synclinator.md` as the reviewer prompt.
- Runs through Bash scripts under `scripts/github/`; no Python code or repo test suite is required for this automation.
- Reviews the PR diff from the current merge base to the PR head and includes the previous Synclinator comment as
  prior state.
- Updates one existing Synclinator PR comment instead of creating a new comment on every commit.
- Fails the workflow when Critical findings are present, which blocks merging when required checks are enforced.
- Does not fail the workflow for Warning findings, but also does not auto-approve while warnings exist.
- Auto-approves only when all of these are true:
  - score is at least 4.0 out of 5
  - Critical finding count is zero
  - Warning finding count is zero
  - non-test, non-markdown changed line count is below 500
- Comments that manual approval is required when the non-test, non-markdown changed line count is 500 or higher.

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
