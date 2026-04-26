# Synclinator PR Reviewer

Synclinator is the automated PR reviewer configured in `.github/workflows/synclinator.yml`.

## Behavior

- Runs on `pull_request_target` against `dev` and `main`.
- Checks out the trusted base commit, then fetches the PR head as git data for review.
- Uses `.github/prompts/synclinator.md` as the reviewer prompt.
- Runs through Bash scripts under `scripts/github/`; no Python code or repo test suite is required for this automation.
- Reviews the diff range for the current event. On later commits, it prefers the incremental `before..head` range and
  includes the previous Synclinator comment as prior state.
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
| `SYNCLINATOR_AI_GATEWAY_URL` | variable | Full Cloudflare AI Gateway OpenAI-compatible chat completions URL. |
| `SYNCLINATOR_MODEL` | variable | Model name sent to the configured endpoint. |
| `SYNCLINATOR_PROVIDER_API_KEY` | secret | Optional provider API key sent as the request bearer token. Ignored when `SYNCLINATOR_CF_AIG_BYOK_ALIAS` is set. |
| `SYNCLINATOR_CF_AIG_TOKEN` | secret | Optional authenticated gateway token sent via `cf-aig-authorization`. |
| `SYNCLINATOR_CF_AIG_BYOK_ALIAS` | variable | Optional Cloudflare AI Gateway BYOK key alias, for example `default`. |

For Cloudflare AI Gateway with OpenRouter BYOK, use the native OpenRouter endpoint:

```text
https://gateway.ai.cloudflare.com/v1/<account_id>/<gateway_id>/openrouter/v1/chat/completions
```

Then set the model to an OpenRouter model id:

```text
deepseek/deepseek-chat-v3.1
```

## Review Blocks

Synclinator comments are intentionally structured into three severity blocks:

- Critical: merge-blocking issues. These fail the workflow and should be treated as required remediation before merge.
- Warning: issues that should be fixed before merging. These do not fail the workflow, but prevent automatic approval.
- Suggestion: nice-to-have improvements. These do not block merging or automatic approval.
