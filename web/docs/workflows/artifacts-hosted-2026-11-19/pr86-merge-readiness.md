# PR #86 merge verification

The user authorized completing the remaining checks and merging once green. This verification uses the clean Artifacts release worktree, with parent `fd40549b184e523fc0af4def51da717bfb5caa09` and main `3925759cd8dcb176b76609a4e65cd4ae8b617d38` (Integrations PR #87). The original shared workspace remains untouched.

## Shared integration

The main merge had one conflict in `AgentsWorkspace.vue`: both changes select native SplitLayout companion mode. The resolution preserves Artifacts' `panelOpen && artifactsNarrow` condition and split fallback, and adopts main's `toolsNarrow` watcher and `(integrationView || mcpView || mcpCatalogView)` condition. The ten other files changed by PR #87 are byte-identical to main. SDK, Acorn archives, lockfile, Chat, Usage and shared SVG ownership are preserved. The Chat owner confirmed no active renderer/package lease; the coordinator confirmed no merge-order dependency on unshipped Mentions SDK work.

## Verification

All 634 unit tests, build/typecheck, ESLint/Stylelint, two lint-consumer tests and P01–P17 scene coverage pass on the combined source. The complete first 1,712-case browser matrix finished with **1,711 passed and one failed**, with no skipped cases. All 94 Artifacts cases and the 44 integrations/TP10/TP11 cases passed.

The first browser run's failure was the existing P14 relationship test: after the saved agent reloads, the Agent relationships section was absent for the assertion's five-second window. The mutation and saved-parent assertions before reload passed. Three unchanged isolated repeats passed. By this checkpoint, a same-order diagnostic replay had also passed the previously failing test, with synthetic failure screenshots/traces enabled and the same assertions/timeouts. The replay's final result and fresh hosted check results are recorded on PR #86. The cause remains unconfirmed; repeats do not change the first aggregate result.

Independent native review used the synthetic preview, with no hosted data changes. At 390 × 844 both Artifacts details and the integration editor receive a 374 × 828 companion area with no document overflow. The integration Save action is visible. Dirty Keep plus desktop/phone resizing retains the draft; discard returns focus to Add integration, and closing Artifacts details returns focus to its opener. Screenshots were visually inspected and browser error logs were empty. The owned review tab closed, its server stopped, and the viewport reset.

The required `review-ui-before-push` description ran again for `/configuration/artifacts` against `origin/main`. Authenticated Bugspray tools remain unavailable, so there is no hosted rule selection, revision provenance, trace or verdict. The built-in Acorn detection warning is retained. Independent review and clean design lint are separate from that unverified hosted check.

## Remaining hosted gate

The fresh retries on the prior PR head failed before any steps: [frontend attempt 2](https://github.com/esconsulting-io/agentflow-standalone-app/actions/runs/44559340546/attempts/2) and [runtime attempt 2](https://github.com/esconsulting-io/agentflow-standalone-app/actions/runs/44559340092/attempts/2). GitHub reports: “The job was not started because an Actions budget is preventing further use.” The human subsequently reported that the budget was restored. Fresh hosted checks must pass on the reviewed combined head before the conditional merge. No check status, workflow, repository setting or billing setting was changed to bypass the earlier blocker.

The historical hosted deployment remains application source `4b2b0f840b465e8f31e6e0f65c123ee6d9856441`, Worker `c242ef98-8619-4ed8-9953-574b97858793`. Its connected-flow evidence and retained QA state remain in `release.md` and `receipt.json`. The new combined source has not been deployed in this verification.
