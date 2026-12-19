# Integrations product-design re-review — November 19, 2026

Request: Fix INT-R1, INT-R2 and INT-R3 using product design, then re-review Integrations and provide the updated grade.

Reviewed product commit: `03fdf07669a30acc642a47228f16d38d020efca5`, based on main `5d8b17f`. Branch: `andy-codex/integrations-review-fixes`.

The numerical assessment below is historical. A subsequent adversarial review found and fixed an additional save-state failure (INT-A1), recorded in the follow-up at the end. That follow-up did not assign a new numerical grade.

The runtime uses the exact Acorn 0.86.2 candidate recorded by `docs/workflows/chat-ui-package-candidate.json`, built from source `63df19cca5c39657cddd0d2b42b24225785e27b3`. All five archive hashes were verified before the app's frozen-lockfile installation. No dependency or package-candidate changes form part of this fix.

## 1. Overall grade and why

**A+ — 100/100 · Acorn product-design — Integrations**, up from **B+ — 89.2/100**.

All three findings are resolved in the verified local scope. No further actionable product-design findings were observed in the reviewed states. This is the consuming page's grade under the [Acorn product-design rubric](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/c0ef8099/context/product-design/grading.md), not a claim that every provider, browser, theme or assistive technology has been certified.

**Independent product-design review: Pass. Required Bugspray handoff check: Unverified.** The hosted change-detection, rule-selection and review tools are unavailable in this session, so there is no Bugspray trace or selected-rule verdict. The numeric grade reflects the independently verified criteria; it does not turn that missing required check into a pass or establish complete handoff acceptance.

The whole-surface component check preceded control and polish assessment. Native Collection/DataTable, CodeViewer, Panel, Form and root SplitLayout remain the appropriate owners. No verified primitive bypass or other material-failure ceiling applies.

## 2. User benefit assessment

People need to find an integration, trust its saved configuration and connection result, recover safely when a request is uncertain, and edit without losing their place.

**INT-R1 — Resolved: One connection result across both views.** The collection and detail now use the same connection-label function. Reactive, owner-scoped uncertainty overrides historical saved success, including after closing/reopening and after a request is marked reviewed. Reviewing a request releases the repeat guard without converting uncertainty into success. A received result awaiting saved-state verification appears as **Verifying result** in both views; confirmed results appear as **Passed this session** or **Failed this session**. A new confirmed test replaces the unknown state.

The host still owns transport, saved-revision checks and session state; the shared components render those supplied values. Browser checks verify concurrent row/detail agreement, reviewed-but-still-unknown state, reopening, and pending-readback recovery. Evidence: [unknown-test-recovery.png](/tmp/integrations-fixed-evidence-20261119/unknown-test-recovery.png).

**INT-R2 — Resolved: Show the recovery that can help.** An unknown test now exposes its original request, API-log acknowledgement and **Allow a new test** action immediately, ahead of the code example. The ineffective saved-state action and its test-only refresh branch were removed. **Check saved integration** remains available for an unresolved save or known-result readback. Request acknowledgement remains disabled while a save is unresolved and never sends a request itself. The reused creation dialog follows the same policy.

Browser checks verify visible acknowledgement, blocked repeat testing, pending-save precedence, original request identity after metadata edits, retained drafts, and exactly one request until a user explicitly starts a new test. The fix removes the decision and repeated explanation that caused the previous workflow and information-clarity deductions.

**INT-R3 — Resolved: Use the work area for phone editing.** Integration creation and details now use native SplitLayout companion mode when the primary and detail panes cannot both fit. The collection stays mounted, preserving search and return context. Closing restores focus to its originating control after the collection becomes available. Resizing between phone and desktop retains the draft.

At **390 × 844**, the measured Panel begins at **9px** and receives **826px** of height, versus approximately 422px before the fix. The credential field and Save action are visible in the tested ordinary editor. Long names remain available in the form; document width stays 390px. Browser checks cover resizing, Clear, Close, keyboard Escape, discard confirmation, RTL, enlarged text and reduced motion. Evidence: [editing-narrow.png](/tmp/integrations-fixed-evidence-20261119/editing-narrow.png).

## 3. Supporting scores

The same native criteria, maxima and weights used in the previous review are retained. The prior deductions are removed because their observed causes are resolved; there are no unsupported discretionary deductions or bonus points.

| Area | Grade | What determines the score |
| --- | --- | --- |
| Visual system · 25% | A+ · 100/100 | Native semantic styling, readable controls, shared typography and verified spacing inheritance; no application control skin added. |
| UX · 20% | A+ · 100/100 | Consistent result, relevant recovery, preserved repeat guards/drafts/context, and suitable phone editing space. |
| Composition · 25% | A+ · 100/100 | Correct enclosing components and a consistent host-state handoff to collection and detail. |
| Layout · 20% | A+ · 100/100 | Native root split/companion behavior, one Panel owner, retained collection and tested return focus. |
| Information clarity · 10% | A+ · 100/100 | Current outcome agrees across views; necessary request review is exposed in the relevant state without the ineffective saved-state action. |

Native criterion scores, each **A+**:

- **Visual system:** Color 30/30; Spacing 25/25; Typography 25/25; CSS discipline 20/20.
- **UX:** Workflow fit 30/30; Context preservation 25/25; Commit model 20/20; Risk handling 15/15; Escalation 10/10.
- **Composition:** Right component 40/40; Composition 40/40; Reuse 20/20.
- **Layout:** Shell/structure 30/30; Chrome 25/25; Scroll/split model 25/25; States/regions 20/20.
- **Information clarity:** Primary value/action **20/20 — A+**; Scanability **25/25 — A+**; Copy economy **20/20 — A+**; Non-duplication **15/15 — A+**; Progressive disclosure **20/20 — A+**.

Weighted result: **25 + 20 + 25 + 20 + 10 = 100/100**. Deductions: none in the verified scope. Ceilings: none triggered.

Application requirements are assessed separately under [the AgentFlow extension](../../.agents/skills/acorn-ui-product-design-extension/SKILL.md); it has no separate numeric rubric and adds no second scoring penalty.

| Application check | Result |
| --- | --- |
| Whole-surface component ownership | **Pass:** Native Collection/DataTable, CodeViewer, Panel/Form and workspace split; no rebuilt applicable component family. |
| Trustworthy result across list and details | **Pass:** INT-R1 resolved for unknown, reviewed, pending verification and confirmed session outcomes. |
| Contextual recovery and safe repetition | **Pass:** INT-R2 resolved; saved-state checks remain for saves/readback, and request review sends no test. |
| Narrow editing and retained context | **Pass:** INT-R3 resolved; 826px Panel at 390 × 844, no document overflow, draft/search/focus retained. |
| Collection search/loading/empty/error/no-results/permission states | **Pass:** Existing rendered checks. |
| Conditional unsaved footer, Clear/Save, validation and failed-save retention | **Pass:** Existing integration and shared Panel checks. The explicit app convention retains the unsaved message with native footer controls. |
| Native typography/icons and shared spacing | **Pass** in the inspected light-theme scope. Inherited gap changes 16px → 24px → 16px at runtime. |
| Required Bugspray review | **Unverified:** Hosted tools unavailable; no selected rules, revision IDs or trace ID can be claimed. |
| Connected Auth0/provider verification and screen-reader operation | **Unverified:** Not exercised by the fixture-backed local checks. |

## 4. What we reviewed

**Graded surface:** `/configuration/tools?section=integrations` — collection, existing-record details, custom API creation/edit/save, testing, unknown-result and save/readback recovery, code reference/copy, and return to the collection.

**Page context inspected:** AppLayout/MainWorkArea and root SplitLayout, Tools tabs, supplied Panel body/footer, SettingsSection/UnsavedChangesFooter, and the reused integration-creation Dialog in Tool authoring. Neighboring MCP layouts were regression-tested; whole MCP management and whole Tool Authoring were not graded.

**Workflow coverage:** Local fixture-backed page workflows from collection entry through editing, validation, readback, connection testing/recovery and return. The reused creation flow checks retained tool drafts. These are bounded local workflow checks, not connected provider or production end-to-end verification.

**Verified live:** Desktop and 390px layouts; row/detail status agreement; unknown and reviewed outcomes; known-result readback recovery; no automatic test replay; pending-save guard; original request facts after edits; collection result states and search; create/edit/Clear/save/failure behavior; nested creation; CodeViewer copy; keyboard/focus/confirmation; resizing with a draft; RTL/enlarged text/forced colors/reduced motion; primary-action text contrast; long identity; no phone document overflow; inherited shared spacing. Screenshots were inspected directly, including desktop recovery, phone editing and phone CodeViewer.

**Assessed through source/tests:** Shared versus host ownership, owner-scoped state and revision checks, permission/test/save guards, responsive workspace view selection, close/focus handoff, form credential semantics and the reused recovery policy. ConfigurationForm remains unsuitable as a mandatory replacement for this installed secret/replacement form contract; native Form is retained. No full dark-theme, all-browser or screen-reader certification is asserted.

**Shared-control inventory:** Collection owns heading/search/actions/result composition; DataTable/Table own row and responsive-column presentation. CodeViewer owns formatting/wrapping/copy. Panel owns header/dismissal/footer. Form/FormField/Input/Select and Checkbox own native field interactions. ContentSection, InformationList, Heading/Text, Button, Box/Stack and Dialog provide the supplied content. SettingsSection retains its native Disclosure; required unknown-test recovery is directly visible in ContentSection. The app owns permissions, records, mutation/recovery state and result labels. AppLayout/MainWorkArea/SplitLayout own shell and pane geometry. No new control styling or layout primitive was introduced.

**Checks:**

- **60 distinct relevant browser checks passed:** `integrations-design.spec.ts` (15), `tools-tp11.spec.ts` (12), `tools-tp10.spec.ts` (13), `mcp-add-flow.spec.ts` (7), `split-panel-actions.spec.ts` (6), and `split-panel-transition.spec.ts` (7). A focused repeat additionally passed the strengthened known-result readback assertion; repeated tests do not inflate the distinct count.
- **One temporary runtime observation probe passed:** Long identity at 390px, Panel measurement, overflow and shared spacing inheritance. Its script was preserved outside the repository and removed from product tests.
- **600 unit/runtime tests passed** on the final source; build, lint and scene coverage passed. Scene coverage reported no missing, duplicated, misplaced, skipped/empty, foreign or unregistered steps.
- Browser checks initially caught the new phone return-focus issue and two test expectations tied to removed or misidentified UI. Those were corrected; the final affected suites pass. No failing final check is being omitted.
- Required `review-ui-before-push` was attempted. The project link is `agentflow-standalone`; no hosted `get_ui_change_detection`, `select_ui_rules` or `review_ui` tools are available. The change-description script ran with its built-in Acorn fallback and warned that project-specific detection settings were not supplied. That warning, description and absence of a hosted verdict remain recorded; no independent check is presented as a Bugspray verdict.
- Evidence: `/tmp/integrations-fixed-evidence-20261119/`, including `focused-final.log`, `regression.log`, `panel-regression.log`, `readback-check.log`, `runtime-probe.log`, `runtime-observation.json`, `unit-final.log`, `build-final.log`, `lint-final.log`, `scenes.log`, `ui-change.json`, `ui-change.log`, screenshots and the preserved runtime probe. Tests ran in the isolated checkout at the reviewed product commit; the managed worktree contains that same product commit.

**Changes made:** Fixed the shared connection label and reactive uncertainty handoff; exposed request review and removed test-only saved-state refresh; applied companion mode to narrow integration editing; retained hidden collection controls as valid return-focus candidates; strengthened existing regressions and added one phone layout/context test. No app-owned control styling or dependency changes. Changes are committed on `andy-codex/integrations-review-fixes`; no merge or deployment is part of this request.

## Adversarial follow-up — November 19, 2026

Reviewed the fixes at `54aeb2d` in separate correctness, user-requirement and risk passes in the same agent. No tracker ticket was supplied. The three requested behaviors remain the scope: consistent test status, actionable recovery, and retained phone editing context.

**INT-A1 · P1 · Fixed — Preserve the test result when a save does not happen.** Clicking Save cleared the detail's test feedback before validating fields or receiving a write response. An invalid form therefore changed details from **Passed this session** to **No saved result**, while the collection retained the confirmed result. A rejected metadata write also erased **Verifying result** from details and removed **Check saved integration**, losing the available recovery action for that test.

Both paths were reproduced against the reviewed product commit before the fix. The host now preserves the result through validation and known write rejection. A shared reset clears the collection and detail together when a write is accepted or reconciled. The tests also establish that an accepted metadata change invalidates the old session result, recovery preserves the unsaved draft, and none of these actions repeats the connection test.

**Standards and request checks:** The correction stays in the existing Integrations state owner. Native Collection, Panel, recovery controls and SplitLayout retain their responsibilities. The keyboard row-activation path was exercised on a phone and returned focus to the activated row. No additional confirmed findings remain after the follow-up passes.

**Verification:** All **49 affected browser checks** passed: the three new adversarial regressions, Integrations design checks (15), TP10 (13), TP11 (12), and shared Panel action checks (6). All **600 unit/runtime tests**, build, lint, lint-rule tests and scene coverage passed. The two failing save-state regressions fail against the pre-fix implementation and pass with the correction. Logs are in `/tmp/integrations-adversarial-evidence-20261119/`, including `baseline.log`, `browser.log`, `unit.log`, `build.log`, `lint.log`, `lint-rules.log`, and `scenes.log`.

**Risk and verdict:** The material risk is misleading people into repeating a connection test after losing its result or recovery controls. The regressions verify that the original test remains the only request. The confirmed finding is fixed and local verification passes. Required hosted UI verification remains incomplete: Bugspray tools are unavailable, so there are no selected-rule revisions or review trace. The change-description script ran with the built-in Acorn fallback and recorded that project-specific detection settings were unavailable in `ui-change.log`. As the [required UI review skill](../../.agents/skills/review-ui-before-push/SKILL.md) instructs, “If the server, project, rule set or browser is unavailable, report the blocker and any independent verification.” This local result is not a Bugspray verdict or connected-provider verification.

**Pre-merge follow-up:** A credential-only retry after a partially saved operation could still clear a newer test result when it reused an earlier metadata acknowledgement. A regression reproduced the lost test-readback recovery. Reusing that acknowledgement now preserves the later test; an actual accepted credential write still invalidates it. The regression also verifies that checking the test outcome retains the replacement credential draft and repeats neither the metadata write nor the test.

After merging current main, the complete local eight-shard browser matrix passed **1,617 checks** on `20dd335`. After the final credential-retry correction, all **50 affected browser checks**, **614 unit/runtime tests**, build and lint passed again. Lint-rule tests and scene coverage passed on the merged baseline. GitHub Actions jobs could not start because “an Actions budget is preventing further use”; these local results are separate from hosted CI. The required UI-review workflow was attempted again with its built-in Acorn detection fallback; hosted Bugspray tools remain unavailable. Evidence is in `/tmp/integrations-merge-evidence-20261119/`, including the eight `shard-*.log` files, `credential-retry-before.log`, `final-browser.log`, `final-unit.log`, `final-build.log`, `final-lint.log`, `final-ui-change.log`, and `actions-budget-annotations.json`.
