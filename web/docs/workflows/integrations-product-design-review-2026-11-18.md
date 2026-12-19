# Integrations product-design review — November 18, 2026

## Merge validation on current main

The merge branch starts at `0d439f4` and incorporates `9106408`, preserving main's existing Collection composition, connection-result overlay, navigation transitions and disabled-action tooltips. It adds the responsive priority DataTable, CodeViewer, labeled Auth field, saved-status details, unknown-test recovery and focus fixes. The native DataTable patch uses explicit `rowActivation: 'request'` for pointer, Enter and Space requests with row focus return. Boolean activation retains its existing pointer behavior, and unhandled requests still use the identity control. The Dialog guard continues rejecting unavailable opening but accepts a retained closed dialog in an inactive pane. Unrelated work in the shared checkout is excluded.

Validation: **69 browser checks passed** after incorporating current main, including the original 58 checks plus disabled-action and panel-transition regressions. The wider Tools run exposed that adding keyboard row stops to every DataTable displaced the focus return after switching tools. The final patch makes that behavior opt-in for Integrations. **17 affected cases passed** with the final code: all 14 Integrations design cases, pointer/Enter/Space row activation, the updated catalog-column assertion and Tools switch/close focus. **586 unit/runtime tests**, production build, Acorn lint, two lint-rule tests and scene coverage passed. Assertions retain saved-state, request-count, permissions, draft preservation and focus behavior. The native CodeViewer adds its own copy-status live region, so connection-result assertions target their intended nonempty status. Screenshot inspection confirms both primary table columns at 390px and the native CodeViewer/footer.

**Repository-wide frontend CI is not green.** Model Access tests still assume the earlier settings layout; `local/model.settings.load` and `local/model.credential-source.draft` also fail on a pristine checkout of main at `9106408` (`/tmp/integrations-baseline-browser.log`). The broader run has other failures outside the Integrations scope, including disabled-action assertions. Those tests and product flows are retained; this review does not claim they pass or resolve them. The switched-tool focus regression introduced during this port was corrected and verified separately. GitHub reports no required status checks configured for the app branch. The merge uses the scoped evidence above and does not certify the entire repository.

The repository's `review-ui-before-push` skill was run for `/configuration/tools?section=integrations`, project `agentflow-standalone`. **Bugspray remains unverified:** no change-detection, rule-selection or review tool is connected, so no rules, revisions, verdicts or trace ID were obtained. The description script used its built-in Acorn fallback and reported that warning. Independent source, rendered browser, lint and build evidence above does not constitute a Bugspray pass. Local evidence: `/tmp/integrations-merge-{final-focused,overlay,unit,final-build,final-lint,lint-rules,scenes}.log` and `/tmp/integrations-merge-ui-change.json`.

The scores and earlier verification below describe the original reviewed snapshots; this merge validation assigns no new numeric grade. Live-provider behavior and screen-reader announcements remain unverified.

## Review history

The initial corrected design review scored **A — 94.1/100**, compared with the preceding **C — 74.7/100** review. All nine original Integrations findings remain resolved. The subsequent adversarial review found and fixed two additional recovery defects, documented below; it did not assign a new numeric grade.

The review used the updated canonical [product-design skill](</Users/andyswansburg/Documents/ChatGPT/Acorn UI_ Product-design guidance/work/agentflow-ui-neutral/.agents/skills/product-design/SKILL.md>) and this application's [Acorn extension](../../.agents/skills/acorn-ui-product-design-extension/SKILL.md). It assessed component ownership before controls, layout, copy and scoring.

Reviewed the working tree based on `c2472b9d22efa4d2e30efe50a410464a0e9c89df`, with Acorn Elements/Tokens/Vue pinned to 0.85.2 and the checked-in package patches. This is a local Chromium preview assessment with independent HTTP fixtures, not a deployed or live-provider verification. No commit or deployment was performed.

## Whole-surface component check

| Responsibility | Verified implementation | Result |
| --- | --- | --- |
| Application shell, selected-record split, scrolling and dismissal | Existing AppLayout, root MainWorkArea, SplitLayout and Panel; Tools tabs and SurfaceHeader remain in the primary pane | Pass |
| Integration management composition | [ToolsCatalogTable](../../src/components/tools/ToolsCatalogTable.vue) uses Collection for identity, search, actions and loading/empty/no-results/error results | Pass |
| Records, sorting and responsive columns | Acorn DataTable with native Table rendering; application owns rows, filtering, sorting, permissions and writes | Pass |
| Read and copy an integration example | [IntegrationReference](../../src/components/tools/IntegrationReference.vue) uses CodeViewer with JavaScript highlighting, wrapping and native Copy feedback | Pass |
| Focused API creation/editing | Shared [CustomApiIntegrationForm](../../src/components/tools/CustomApiIntegrationForm.vue) composes Form, FormField, Input and Select; native controls retain values and constraints | Pass |
| Saved facts and operation recovery | InformationList plus the application-owned [IntegrationTestRecovery](../../src/components/tools/IntegrationTestRecovery.vue), composed from native ContentSection, Disclosure, Form, Checkbox and Button | Pass |

Verified installed declarations and implementation, including the patched Collection/DataTable composition. ConfigurationForm's installed field union has no password/secret field or native password-control contract; the focused credential form uses the documented Form/FormField composition rather than inventing a ConfigurationForm API. The nested authoring reference chooser remains a contextual selection table, rather than another tenant management page.

No applicable Acorn family is rebuilt on the Integrations management surface. The previous component-adoption ceilings therefore no longer apply.

## Corrected findings

| Reference | Delivered correction | Verification |
| --- | --- | --- |
| INT-00 | Replaced the separate heading/search/action/results composition with Collection around DataTable | Native owner assertions; populated, loading, empty, no-results, read failure and Retry |
| INT-08 | Replaced the bare code block with CodeViewer in both the settings and authoring references | Copy writes the generated public example; no credential value is included |
| INT-02 | Capture the actual active shadow-root control; patched modal restoration honors an explicit same-document final-focus target | The **first** header Close → Keep editing returns focus to Close and preserves the draft; Discard returns to the origin |
| INT-03 | An unknown connection test permits editing and saving settings. Repeating a test requires reviewing the previous request and an explicit acknowledgement | Checking saved state and acknowledging review send no test; only a subsequent Test connection sends another request. Unknown status survives review and reopening until a confirmed test response |
| INT-04 | Installation is tertiary and credentials secondary; identity and connection outcome remain primary. Details expose installation, credentials, connection and the full saved description | At 390px both primary columns are completely in the viewport; details retain the other values and the document does not overflow |
| INT-05 | Use the existing approved `#1d4ed8` palette value through the shared Syncly primary token patch | Computed normal, hover and pressed primary-action text contrast each meets 4.5:1 |
| INT-06 | Auth uses FormField's associated visible label around Select and inherits the form control size | Native accessible combobox name and keyboard operation; no local label styling |
| INT-07 | Removed duplicate Cancel actions from the panel and nested integration dialog | Close, Escape, Keep editing and Discard remain covered; pending writes cannot be dismissed |
| INT-09 | No-match copy now says “Try a different search.” | Rendered no-results state and Clear search; no mention of an unavailable group filter |

INT-01, the previously closed Escape issue, remains closed and adds no deduction. Cross-flow tests continue to cover it.

Additional checks during implementation preserved the draft when saved metadata changed during an unknown test; the older revision cannot silently adopt the new revision and overwrite it. The recovery acknowledgement never changes an unknown result into a success claim. Nested empty-reference copy now points to the available New integration action. Workspace access revalidates through the existing lifecycle, with a contextual Retry when verification fails.

## Adversarial findings and fixes

The follow-up reviewed the Integrations changes, their shared authoring dialog and operation handling. It was a separate pass in the same chat, without an independent reviewer. No tracker brief or PR was supplied; the review used repository standards and the behavior requested in this conversation.

| Reference | Reproduced failure | Correction and verification |
| --- | --- | --- |
| INT-A1 | After an unknown test, a metadata save with a lost response or failed readback could stay locked forever. Check saved integration handled the test first and never reconciled the pending write. A previously checked review control could also remain enabled while its action silently did nothing. | Reconcile the pending write first. Keep request-review controls disabled, with an explanation, until save verification finishes. Both failure paths now recover without repeating the write or the connection test; the unknown-test guard remains after reopening. |
| INT-A2 | Saving a different API URL changed the request-review facts to the new URL, directing the user to the wrong API logs for the earlier test. | Capture the public integration ID, reference, API URL and timestamp when dispatching the test. Both hosts render those original facts, labeled “API URL at test time,” after later edits and reopening. No credential is retained in these facts. |

Four focused browser regressions failed on the pre-fix behavior and passed after correction: the two save-recovery paths, disabled acknowledgement during an unconfirmed save, and the original request URL after a metadata change. The shared nested dialog also verifies its request facts. Component ownership remains with Collection, DataTable, Form/FormField, CodeViewer and the existing application recovery composition.

Final follow-up verification:

- **42 scoped browser checks passed:** all 37 checks in the Integrations design, TP10 and TP11 files, plus five TP13 checks for permissions, tenant/context replacement, close-focus return and stale actor writes.
- **289 unit/runtime tests passed** through `pnpm test`.
- **Build passed**, including Vue/TypeScript checking. The existing chunk-size and ineffective-dynamic-import warnings remain.
- The final browser run used a stable source snapshot because other UI edits were arriving in the shared workspace. The affected production files matched the workspace by SHA-256. Tests open Connection settings through its native disclosure; concurrent settings-section changes were preserved.

Evidence is under `/tmp/integrations-adversarial-20261118-5195/`: `before.log`, `after.log`, `final-integrations.log`, `final-authority.log`, `unit.log`, `final-build.log` and `final-screenshots/`. The snapshot's local server permits the shared installed font assets; its server-only adjustment was not applied to product code.

The broader Tools failures identified during this follow-up were resolved in the cleanup below. Live-provider and screen-reader verification remain outside the local evidence.

## Remaining Tools regressions resolved

The subsequent cleanup used the current Acorn 0.85.3 packages and preserved the closed-by-default settings behavior.

- Tests open Scope availability, MCP settings, credentials and SDK integration settings through their visible native summaries before editing. Scope-change checks now use the section that owns the visible scope name. Permission, persistence, confirmation, credential-clearing and no-replay assertions remain intact.
- The Elements package patch checks whether a Dialog's host is available when opening is requested. A retained **closed** dialog may live in a hidden or inert pane without a false warning. A regression verifies that opening a hidden dialog is still rejected, and that normal opening, closing and focus return work afterward.
- Closing a tool draft now uses the existing focus-settling helper after the split layout updates. The context check prevents a delayed return from focusing a draft in a replaced workspace. The wide/narrow authoring test reproduces the former focus failure and passes with the fix.
- The nested integration test uses the retained Close action. Tab styling is compared with a real native Tabs reference for both selected and unselected states, replacing assumptions that their colors must match or that a zero-width border must compute to transparent.

Final cleanup verification:

- **245 browser checks passed:** all 226 Tools checks, all 14 Integrations design checks, one Dialog availability regression and four relevant disclosure checks.
- **289 unit/runtime tests passed** through `pnpm test`.
- **Build passed**, including Vue/TypeScript checking. The existing bundle warnings remain.
- The shared browser helper passed a strict TypeScript check. Scoped whitespace checks passed.

Verification ran against a stable source copy; the 24 production files covering Tools, its settings composition, authoring and focus handling matched the workspace. The package patch was applied through an offline pnpm install, with its lockfile hash updated. After a concurrent ConfigurationForm dependency change, the six focused checks and build also passed with the refreshed lockfile. Evidence is in `/tmp/tools-settings-fixes-20261118-5198/`, including `before.log`, `dialog-before.log`, `rechecked.log`, `final-browser.log`, `final-disclosures.log`, `unit.log`, `current-build.log`, `current-dependencies.log` and `helper-typecheck.log`.

The previously reported Tools failures are cleared. These results cover the named local suites, rather than hosted CI or every application browser test.

## Design grade from the initial corrected review

Points follow the canonical rubric; project checks below add no separate penalty.

| Group | Criterion points, in rubric order | Score | Weight | Weighted points |
| --- | --- | ---: | ---: | ---: |
| Visual design | Color 30/30; spacing 24/25; typography 22/25; CSS discipline 20/20 | 96/100 | 25% | 24.0 |
| Workflow | Fit 28/30; context 24/25; commit model 18/20; risk 13/15; escalation 9/10 | 92/100 | 20% | 18.4 |
| Components and composition | Choice 40/40; composition 39/40; reuse 19/20 | 98/100 | 25% | 24.5 |
| Layout | Shell 28/30; chrome 24/25; scroll/split 19/25; states 19/20 | 90/100 | 20% | 18.0 |
| Information clarity | Primary action 20/20; scanability 23/25; copy economy 17/20; non-duplication 14/15; disclosure 18/20 | 92/100 | 10% | 9.2 |
| **Total** | | | **100%** | **94.1 — A** |

Remaining deductions reflect observed costs rather than unresolved versions of the nine findings: the retained vertical split leaves a shorter editing viewport on a phone; wrapped annotated code and the recovery explanation require substantial scrolling; request review requires checking an external API's logs; and the two hosts still repeat a small amount of action/footer wiring around the shared form, example and recovery bodies. Actions remain reachable and drafts remain protected. There is no material-failure ceiling.

## Project checks and evidence

| Applicable project requirement | Source | Evidence | Result |
| --- | --- | --- | --- |
| Native components, styling and approved palette | Acorn extension: Native Acorn styling | Source ownership check, rendered native controls, shared token/package patch; no page color or control-skin override | Pass |
| Collection search and applicable result states | Acorn extension: Collections and search; data-backed states | Collection loading, empty, no-results, error, Retry and permission cases | Pass |
| Responsive identity and complete-value access | Acorn extension: Tables | 390px full-viewport primary-column assertions; saved status and full description in details | Pass |
| Form labels, defaults and native form ownership | Acorn extension: Forms and labels | Auth combobox name, form association, keyboard selection, validation focus and no nested forms | Pass |
| Native shell/split ownership | Acorn extension: Main-content body presets; Reuse layout behavior | Wide and narrow screenshots; root split, retained primary content and reachable footer | Pass |
| Contextual recovery rather than persistent refresh | Acorn extension: Refresh and recovery actions | Lifecycle access revalidation; contextual Retry/Check saved integration; no automatic test replay | Pass |
| Icons, focus and accessibility-related interaction | Acorn extension: Icons; canonical native interaction guidance | Real local font assets; first-close focus, Escape, keyboard Select/Disclosure/Checkbox; forced colors, reduced motion, RTL and 200% root text at 390px | Pass |

Final verification:

- **77 browser tests passed:** 30 in `integrations-design.spec.ts`, TP01 and TP11; 47 in TP10 and TP13. The 10 design regressions include component adoption, all Collection result states, copy, narrow priority columns, first-close focus, metadata saves during unknown tests, local-only acknowledgement, stale-revision protection, nested context retention and interaction-state contrast.
- **32 unit tests passed:** integration settings/testing, Tools workspace, SDK Tools and authoring.
- **Build passed**, including Vue/TypeScript checking. Bundling reports chunk-size and ineffective-dynamic-import warnings.
- Scoped tracked-file whitespace checks passed.

Raw logs and screenshots: `/tmp/integrations-fixes-20261118-5193/`. Final browser logs are `final-corrected-browser.log` and `final-crossflow-browser.log`; build log is `final-build.log`; unit log is `unit.log`. Screenshots include `collection-wide`, `collection-narrow`, `collection-loading`, `collection-empty`, `no-results`, `collection-error`, `details-narrow`, `code-viewer`, `unknown-test-recovery` and `enlarged-rtl-forced-colors`.

Live Auth0, provider-network behavior and screen-reader announcements were not verified. Fixture and DOM checks do not establish those results. The request-log acknowledgement is a local operator decision and does not confirm a provider outcome.

## New application composition: delivered design decisions

IntegrationTestRecovery's five component-design answers:

1. **Job:** explain an unknown request and permit a deliberate next test after reviewing it; keep metadata editing independent.
2. **API:** accept the original public request facts, reviewed flag, request/save pending states and access state. Emit review/resolve requests; perform no network request and make no success claim. Later metadata edits must not change the request facts being reviewed.
3. **Ownership:** Acorn owns the section, disclosure, facts, form and controls. The integration composable owns identity, permissions, draft state, no-replay guard and accepted resolution. Panel/Dialog retain shell, scroll and dismissal.
4. **States:** unknown, disclosure open/closed, acknowledgement unchecked/checked, busy, pending save verification, unavailable/read-only and invalidated context. Pending writes are verified before reviewing a test; a changed saved revision requires reopening before further editing/testing.
5. **Delivered evidence:** the browser cases verify acknowledgement gating, zero requests on review, explicit subsequent testing, retained unknown status, metadata save/reopen, stale-revision protection and keyboard access. The same component is used by both integration hosts; no new neutral primitive was introduced.
