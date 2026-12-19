# Save Model Default

**Draft — needs workflow review.** The model-policy decision is resolved; the workflow's broader review and verification gates retain their canonical status.

Behavior `config.agents.configure.default-model`, parent `CFG-09`; planned connected definition `e2e/config.agents.configure.default-model`. The [inventory](../behaviors.json) is canonical. Its status remains definition `draft_needs_review`, with preview, approval, implementation Goal, connected E2E and manual QA `not_started`. The user's November 18 model-policy decision corrects the requirement without promoting those workflow gates.

## Behavior and scope

An authorized manager saves Model **Default** for the selected main agent or specialist. The app reads the current workspace runtime model catalog, selects its first executable model in catalog order, and persists the concrete model ID. Models explicitly unavailable or provider-inaccessible are skipped. Saved specialist, pinned and selected default preferences are outside this standalone rule.

Use the accepted Auth0 session and tenant/product/scope context. Backend authorization remains authoritative. Explicit model selections retain their existing validation and do not become Default automatically. Reasoning compatibility remains a separate validation requirement.

## Acceptance checks

1. Open an editable main agent or specialist, choose Default and save.
2. With unavailable and provider-inaccessible catalog entries before two executable entries, persist the first executable entry's ID. A previous explicit model choice does not change catalog order.
3. Confirm the saved value through the SDK and after reload; show the resolved model's name.
4. If the catalog cannot be read or contains no executable model, retain the draft, show the existing recovery guidance and send no invalid configuration write.
5. Preserve permission refusal, unsupported reasoning, cancellation and uncertain-write recovery behavior. Do not read removed model-default preference fields to resolve Default.

## Evidence and verification boundary

The [project decision](../../PROJECT_PLAN.md#model-default-requirement-decision--2026-11-18) records the approved standalone adaptation. The [P02 report](scenes/p02-report.md) retains the earlier source-contract gap as historical evidence. Runtime resolution already exists in `src/lib/agents/config.ts` and `src/lib/agents/create.ts`; this correction changes no executable logic.

The dedicated local definition `sdk/config.agents.configure.default-model` in [p02-identity-model.spec.ts](../../tests/browser/agent-create-edit/p02-identity-model.spec.ts) covers main and specialist saves, disabled/inaccessible entries, persisted concrete IDs and reload read-back. The neighboring no-executable-model and failed-catalog cases retain their own behavior IDs. These are synthetic Auth0/API checks. The connected mapping above and all canonical status objects remain unchanged; no new preview approval or implementation Goal is recorded here.
