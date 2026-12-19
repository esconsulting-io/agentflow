# Fix C (resources, relationships, access variants and delete): report

Current contract (2026-11-18, [ES-965](https://linear.app/synclyus/issue/ES-965)): the parent-removal definition conflict recorded below is resolved by the user's parentless-agent decision and the existing ES Core `0.3.0a140` contract. Keep the requirement that removing the last parent saves `[]`; the app's older refusal and fixture assumptions are superseded. Explicit backend-refusal recovery remains covered separately.

- Branch and PR: `claude/agent-create-edit-fix-c-7a6818`, PR [esconsulting-io/agentflow-standalone-app#45](https://github.com/esconsulting-io/agentflow-standalone-app/pull/45) against `andy-codex/agent-create-edit-integration`
- Base commit on the integration branch: `b5c2bee`
- Date: 2026-11-16
- Scope: the P12, P13, P14, P16 and P17 files, `AgentsTable.vue` and `LiveAgentsEntry.vue`. Nothing in the multi-step create flow was changed.

## Decisions for the coordinator

Two changes follow a registry row against an earlier design-review request, and one row cannot pass. The two changes are small and separate in the code; how to undo each is in its row below.

| Row | What changed | What it costs |
| --- | --- | --- |
| `config.agents.resources.skill.file-error` | The "Retry loading" button on a failed skill file is removed. The row says "There is no explicit file Retry control". The error now says how to read the file again: "Couldn’t load `<path>`. To try again, choose another file and then this one, or close and reopen these details." | PR #31 round 1 asked for that button, and the P13 report had recorded it as a row correction. The design check "an error state has a specific recovery action" is now met by the sentence, not by a control. To undo: restore `edit/P13SkillFiles.vue` and the `skill.file-error` test from `b5c2bee`, keeping the `instructionsLift` line. |
| `config.agents.resources.tool-main-partial` | When a later main-agent tool write fails, the list stays as it was and nothing is read. The notice says "Couldn’t add 3 tools completely. Some of the change was saved and the list doesn’t show it yet. Reload the tools to see what is saved." Every assignment control is disabled until Reload. | PR #34 round 2 (N4) had the page read and show the saved tools at once. The row says "The previous display and an error remain … Reconciliation is needed". The user now presses Reload first, then Try again. To undo: restore the `observed: await observedAfter(…)` line in `resources.ts` and the first case of the test from `b5c2bee`. |
| `config.agents.parents.remove` | No behaviour change, and **the row needs rewording**: it says "Removing the last parent saves an empty list", and Core refuses an empty parent set (422, `validate_parent_ids`). It cannot pass as written against Core. | The page says: "Couldn’t remove SDK Coordinator as a parent. This agent needs at least one parent agent. Nothing was changed. The list above shows the saved parent agents. To remove it, add another parent agent first." There is no Try again, because the same request can never be accepted. Tests: `sdk/config.agents.parents.remove`, `p14/a refusal that cannot succeed on a second try…`. |

I did not edit `docs/behaviors.json`. The first two rows now pass as they read against the synthetic Core; their status is the coordinator's to change.

## Result

| Gate | Command | Result |
| --- | --- | --- |
| Unit | `pnpm test` | 373 passed, 0 failed (7 new in `tests/agents-fix-c.test.ts`) |
| Build | `pnpm build` | passes; the one chunking warning is also on the base |
| Full browser suite | `AGENTFLOW_LOCAL_TEST_PORT=5273 pnpm test:browser` | 753 passed, 0 failed (31.5 minutes, one worker) at `55a8e6c`. After the two relayed changes, the 11 specs they can reach were run again: 303 passed, 0 failed. The full suite was not repeated after them. |
| Coverage | `node scripts/agent-scenes.mjs coverage` | Missing 0, duplicated 0, misplaced 0, skipped or empty 0, foreign 0, unregistered 0 |
| Warnings | every new browser test asserts no console warning containing `acorn-` or `[Vue warn]` | none |

Nine browser tests were added (`p12/` 1, `p14/` 4, `p16/` 1, `p17/` 3) and three `sdk/` tests changed. Commits: `b10594e` (tests and fixture, red), `55a8e6c` (fixes), then this report.

All on Node 24.15.0. No row's `e2e`, `preview`, `approval` or `manual_qa` status was changed. Results are local, against synthetic Auth0 and Core; none of this is connected verification.

## What was fixed

| # | Item | Fix | Test that fails without it |
| --- | --- | --- | --- |
| 1 | Row `tool-main-partial` | `changeResources` no longer reads after a main-agent tool write fails part-way. It rejects with `PartialToolChangeError`; the page keeps the list, blocks every assignment control and offers Reload. | `sdk/config.agents.resources.tool-main-partial` (rewritten); unit "a main-agent tool change that fails after an accepted write…" |
| 2 | Row `skill.file-error` | No file Retry; the error names the two ways to read again. | `sdk/config.agents.resources.skill.file-error` (Retry section replaced) |
| 3 | Row `parents.remove` | None possible; message confirmed clear. | Existing tests |
| 4 | P12 focus race | A test race, not a product race (evidence below). `closePicker` no longer presses a key through a locator. | 48 parallel repeats of `confirmation-error` |
| 5 | Row actions off screen at 390px | Rows are `inspectable` (an Acorn option): pressing a row outside its controls, or Enter or Space on it, opens its details, and focus returns to the row. The name is in view at 390px. Remove is still reached by scrolling the table: recorded as an Acorn gap. | `p12/ a row opens its details when it is pressed outside its own controls…` |
| 6 | Open lows from PR #31 and #34 | PR #31 F4 fixed (a second top-level heading in a skill's instructions no longer renders at the Panel title's level). The rest are Acorn limits or already fixed: see "Lows re-checked". | unit "instructions move up one level only when…" |
| 7 | Orphaned agent cannot be given a parent | `saveParents` attaches a first parent with `agents.subagents.update(parent, id, { parent_ids })`, as Core's `update_sub_agent` accepts it (`attaching_route_parent`), and addresses the agent under that parent from then on. Whenever that attach is unconfirmed (the write had no definite answer, or its confirming read failed) the parent is remembered; `readParents` then reads under that parent first, because the agent's own address answers either way and without parents. A 404 there means it was not attached. Until that read, the attach is refused without a request, so it is never sent twice. | `p14/an agent with no parent can be given one…`, `p14/a first parent whose confirming read fails…`, `p14/a first parent Core applied but answered 503…`, `p14/a first parent sent and not applied…`, seven unit tests |
| 8 | System agent's disabled switch with no reason | The Available cell shows the value and "Managed by AgentFlow"; there is no switch. | `p14/a system agent's availability is shown as a value with its reason…`; `sdk/config.agents.availability.change` (one assertion changed) |
| 9 | Shared save-retry wrapper | Relayed after the PR opened: Fix A moves `moved`, the retry and `relist` into `sdk-context.ts`. That block in `relationships.ts` is byte-identical to `b5c2bee` here, so Fix A's version replaces it without a conflict. The orphan fix keeps its own state (`attaching`) and does not use the retry. | — |
| 10 | Preview ignores the Knowledge Bases setting | The preview repository is given the same access record as a live one (`withAccess`), so the section link is absent and its address lands on Config. | `p16/preview mode honours the Knowledge Bases setting…` |
| 11 | Open lows from PR #43 | F6 is item 8, F8 is item 10. F7 (a Retry that cannot succeed for a non-admin on the workspace picker) is the host's. | — |
| 12 | N4: deleted agent still listed after two failed reads | The repository remembers a delete Core answered as done (`deleteAccepted`). Once its page is left, that agent leaves the catalog and the list says "… was deleted.", with no request needed. A later list read re-addresses the remaining agents. | `p17/an agent Core said it deleted is not shown on the list…`; unit "a delete Core answered as done…" |
| 13 | F4 residue: writers during an unconfirmed delete | Two layers. In the repository, every write and the pre-save checks of Instructions and Prompt Builder ask for a writable handle first, and that is refused while the agent's delete is unsettled, before any request; scoped availability asks the same way. On the page, the two immediate writers that read before they write (a parent change, an assignment or approval change) check the hold first, so no read goes to an agent that may be gone, and they offer no Try again. The list shows availability as a value with "Delete not confirmed". What is not held: reads. Opening a section of an agent that is gone still fails to load, with that section's own message. | `p17/while a delete is unconfirmed every save to that agent is refused with one reason…` (agent gone and agent still there), `p17/while a timed-out delete has not answered…`; unit "while a delete is unsettled every write…" (ten operations) |

No edit was needed in Fix A's or Fix B's files for item 13: the hold is in `src/lib/agents/delete.ts`, and their checks already call `context.handle(id, true)`.

## Added after the PR opened (coordinator relay)

- **`relationships.ts`.** My first version had edited the save-retry block so that a retry could also adopt a first parent's address. That is undone: the block is as on the base. An unconfirmed first parent is tracked in a separate map and settled by `readParents` ("Check saved parent agents"). One consequence: after an unconfirmed first parent that did land, a Config save made before that check is answered at the agent's own address; against the synthetic Core that is a 404 refusal with nothing saved, and the check then settles it.
- **Section title.** The artifact section of a saved agent is titled "Artifacts", as row `config.agents.detail.section.artifacts` names it (it was "Artifact types"). The picker's name and the empty heading follow the title, because Acorn derives them from it: "Select artifacts", "No artifacts assigned". Sentences about the items still say "artifact types".

## Review round 1 (PR #45 at `29f407b`)

| Finding | Fix | Test that fails without it |
| --- | --- | --- |
| F1 Medium: on an agent that is gone, a parent change read the deleted agent and said "Couldn’t read this agent’s parent agents…" | `P14Parents.save` checks the hold before its pre-read and refuses with the held reason, no request and no Try again. The same check is in `P12Assignments` for an assignment and for tool approval, whose refusal used to be followed by a re-read of the section. | `p17/…every save to that agent is refused with one reason…`: the agent-gone step now picks a parent and asserts no request at all; the still-there step asserts no request after each of the two changes |
| F2 Medium: an attach Core applied but answered 5xx was never found | `attaching` is recorded whenever the attach write is unconfirmed, not only when its confirming read fails. A second attach before the read is refused without a request. | `p14/a first parent Core applied but answered 503 is found by the check, with no second write`; unit "F2: a first parent Core applied but never answered…" |
| F3 Low: Try again where it cannot succeed | No Try again after the last-parent refusal, a loop, an agent that is gone, or a held refusal. The last-parent message ends "To remove it, add another parent agent first." | `p14/a refusal that cannot succeed on a second try has no Try again, and says what to do instead` |
| F4 Low: the fixture 404s an attached agent's own-address read | Core's `GET /agent/{id}/config` answers any agent by its own ID with the root shape (`app/endpoints/management.py`, `get_agent_config`). The relationships fixture now answers that read for a specialist the same way. `tests/fixtures/sdk/core.ts` is foundation-owned and its resolver is unchanged; only this one read is answered, in my own domain module. What it exposed is F2, fixed above. | Unit "F2: a first parent sent and not applied…" asserts both reads; the mutant on `attaching` now fails "a first parent whose confirming read fails…" |
| F5 Low, host | Not edited. The second copy is `leaveAlert` (`src/composables/useAgentsWorkspace.ts:222`, which is `saveError`), rendered under the dialog's sentence at `AgentsWorkspace.vue:414` (`v-if="leaveAlert"`). After a refused Save the page's save alert holds the held reason, and the P17 guard's `advice` says the same thing in the sentence above it. Suggested host fix: do not render `leaveAlert` while a blocking guard supplies `advice`. | — |

Tests added for the lines the review found untested:

| Line (at `29f407b`) | Now |
| --- | --- |
| `relationships.ts:130` (a 404 on a first parent is a refusal) | unit "a first parent answered 404 is a refusal with nothing left to settle" |
| `relationships.ts:140`, `:154` (`attaching`) | the F2 unit and browser tests; with F4 the own address no longer hides it |
| `relationships.ts:145` (another set read back) | unit "a first parent answered with another set than was sent…" |
| `relationships.ts:149` (`value.prompt = undefined`) | Removed. The cached prompt does not depend on the agent's address, so the line changed nothing. |
| `P17Delete.ts:105` (the lists show it after all) | `p17/if the lists show the agent after all, it comes back to the list…` |
| `P17Delete.ts:118` | Two of its conditions could not be false where the function is called (it runs only once the agent's page is left, and a delete is "accepted" only while unconfirmed). They are removed; the remaining condition is covered by the list tests. |
| `P17DeleteAgent.vue:46` (leaving for another agent's page) | `p17/an agent Core said it deleted leaves the catalog when its page is left for another agent's, without passing the list` |
| `P13SkillFiles.vue:39` (heading lift in the page) | `p13/a second top-level heading in a skill's instructions stays below the Panel's title` |
| `P17Delete.ts:103` (the scope changed while the quiet read was in flight) | Still untested: it needs a scope change during one held read. |

Red run for this round, with `src/` at `29f407b` and the new tests: the F1, F2 (applied) and F3 browser tests failed on their behavior; the four tests written for surviving mutants passed, as expected of code that was already right.

Gates after this round: `pnpm test` 377 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5273 pnpm test:browser` 759 passed, 0 failed (27.6 minutes); coverage complete.

## Review round 2 (PR #45 at `09b1bfc`)

The branch has the integration branch merged (Fix A, #46). One conflict, in `relationships.ts`: Fix A's shared save-retry was taken and the orphan first-parent helpers kept beside it.

- **N1 (low).** A parents read is held like a parents write. While the agent's delete is unsettled, `read()` in `P14Parents.ts` sends nothing and the section says "Parent agents can’t be changed yet. Check whether this agent was deleted, under Delete agent, first.", with no action. Test: a new step in the p17 "every save is refused" test (Delete in read mode, 204, confirming read fails, then Edit agent). Without the fix the step fails: the deleted agent is read and "Retry reading parent agents" is offered.
- **N2 (low, fixture).** Core finds an agent by its own ID alone for `GET /agent/{id}/prompts/config`, `/prompts/blocks` (`app/endpoints/prompts.py`) and `/tools` (`app/endpoints/management.py list_tools`): each is `get_agent_by_id(id)`. `tests/fixtures/sdk/relationships.ts` now answers those three reads for a specialist addressed by its own ID, through the domains that own them. `tests/fixtures/sdk/core.ts` is foundation-owned and is not edited. Test: "p14/an agent whose first parent may have been saved opens again before the check". Without the fixture change the page does not load. With it the app needed no change: the page loads, still says the outcome is unknown, and the check finds the parent, sent once.
- **Held notices are two sentences**: what was not done, and the one next step ("Couldn’t add Billing Specialist as a parent. Check whether this agent was deleted, under Delete agent, first."). The Save changes reason is "Check whether this agent was deleted, under Delete agent, before saving."
- **The agent may be gone is said once**, by the Delete agent section. No held notice repeats it. A held notice goes when the delete is settled (also one in a section that was not on show at the time).
- **The picker does not stay open over a refusal.** No registry row asks for it to stay open. Focus goes to the refusal's action, or to the assignment's title when it has none, and the picker closes as focus leaves it (parents and the five assignment sections). Three p14 tests that read the picker straight after a refusal now assert it is hidden and open it again for the same assertions.

## The P12 focus race (item 4)

It was the test helper. On the page the order after a failed or unconfirmed change is fixed: the notice renders, two ticks later its action takes focus, and the picker closes because focus left it. A probe that logged every focus change at 1×, 6× and 20× CPU throttling showed the same order each time, with the picker still open for a few milliseconds after "Reload" took focus (2 ms, 19 ms and about 100 ms).

The old `closePicker` pressed Escape on the picker's search box whenever the picker was still visible. Playwright focuses the element it presses. Caught in that window, the press took focus back from "Reload", Escape then closed the picker, and "Reload is focused" failed. Under load the window is wider, which is why it failed twice in full runs and never alone.

The helper now presses Escape on the page's keyboard, and only while focus is still inside the picker. It never moves focus. `confirmation-error`, `retry-confirm` and `save-rejected` then passed 72 of 72 at 12 workers (24 repeats each). The failure could not be reproduced on the base with 48 repeats at 12 workers either, so the proof is the probe's ordering and the helper's mechanism, not a before-and-after failure rate.

## Red evidence

The tests were written against the fixes in the working tree, then run with `src/` restored to `b5c2bee` (tests and fixture kept), then with the fixes re-applied. Commit `b10594e` is that red state.

Unit, `node --experimental-strip-types --test tests/agents-fix-c.test.ts` on base sources: 5 of 5 failed on their own assertions (the two tests added later, for the tool change and the heading lift, fail the same way on `typeof … === "function"`). Examples: `WriteRejectedError: Parent agents can be set only for a specialist.`; `AssertionError: saveInstructions` (the write was not refused).

Browser, the 13 new or changed tests on base sources: 12 failed, each on its behavior.

| Test | Failed on |
| --- | --- |
| `sdk/…tool-main-partial` | Received "Couldn’t add 3 tools completely. The list shows what is saved now." |
| `p12/ a row opens its details…` | The companion Panel never opened |
| `sdk/…skill.file-error` | Received "Couldn’t load scripts/collect.py." |
| `sdk/…availability.change` (denied targets), `p14/a system agent's availability…` | A switch was still there (count 1, expected 0) |
| `p14/an agent with no parent can be given one…` | One write where two were expected: the first attempt sent nothing |
| `p14/a first parent whose confirming read fails…` | Received "Couldn’t add SDK Coordinator as a parent. Nothing was changed." |
| `p14/an agent found to no longer exist…` | The option was not `aria-disabled` |
| `p16/preview mode honours…` | The Knowledge Bases link was still there |
| `p17/an agent Core said it deleted…` | The list still had SDK Specialist |
| `p17/…every save to that agent is refused…` | The refusal alert never appeared |
| `p17/while a timed-out delete has not answered…` | The switch was still there |

The 13th, a test that the saved line's icon stays beside its text at 390px, passed on the base as well: that low (PR #32 R4 F6) no longer reproduces. The test and its CSS were removed rather than kept as a fix with no failing test.

## Earlier tests whose expectation changed

| Test | Change | Required by |
| --- | --- | --- |
| `sdk/config.agents.resources.tool-main-partial` | First case: the list stays at 1 row with the Reload notice (was: 2 rows and "The list shows what is saved now."). The old second case (the read after the failure also fails) is gone, because no read is made; a failed Reload is asserted instead. | Row `config.agents.resources.tool-main-partial` |
| `sdk/config.agents.resources.skill.file-error` | The Retry section (a failed retry, one request for two clicks, focus after success) is replaced by "no button in the file view" and the new sentence. The error text gained its second sentence in four assertions. | Row `config.agents.resources.skill.file-error` |
| `p13/…` at line 335 of the P13 spec | Same error text. | Same row |
| `sdk/config.agents.availability.change`, "denied targets" | A system agent has no switch and its cell reads "On Managed by AgentFlow" (was: a disabled switch, force-clicked). No write is still asserted. | Item 8 of this task (PR #43 F6). No row describes the system agent's availability control; `config.agents.access.system` covers Edit and Delete only. |
| `closePicker` in the P12 spec | See item 4. No assertion changed. | — |
| `tests/browser/agents.spec.ts:209`, `tests/browser/agents-sdk-behaviors.spec.ts:74`, and `kinds.artifacts.title` in the P12 spec | The artifact section's heading is expected as "Artifacts" (was "Artifact types"). | Row `config.agents.detail.section.artifacts` |

No other existing assertion was changed, and none was removed without a replacement.

## Changes outside the owned files

| File | Change | Why |
| --- | --- | --- |
| `src/App.vue` | One import and one line: the preview repository is wrapped with `withAccess(…, { manage: true, knowledgeBases })`. | Item 10. Preview repositories are created only there. No fix session owns the file. |
| `src/lib/agents/scenes/p17.ts` | `unsettledDeleteReason` now lives in `delete.ts` and is re-exported. | One reason for every writer. P17 file, listed for completeness. |

`docs/workflows/scenes/README.md` is foundation-owned and was not edited. Two of its statements are now out of date and are for the coordinator: the ResourceAssignment row that says `inspectable` is not used, and the "Immediate writes" paragraph for the main agent's tools.

## Lows re-checked

| Source | Finding | Now |
| --- | --- | --- |
| PR #34 R1/R2 | Resource sections go h1 to h3 | Still true. ResourceAssignment's title is always an `h3`; an added `h2` with the same name would be a second heading for one section. Acorn gap (already recorded). |
| PR #34 R1 | Per-kind empty copy | Still Acorn's fixed "Choose resources to add them to this section." No option. Acorn gap (already recorded). |
| PR #34 R1 | Row order | Rows are grouped by category in catalog order; the component renders no group heading in rows. Nothing further without a hand-built table. |
| PR #34 R2 N7, R3 N7 | View and Remove off screen at 390px and beside the Panel | Details now open from the row. Remove still needs the sideways scroll: the table minimum is an inline style (`28 + 14n` rem) and Acorn Table has no scroll cue option. Gap. |
| PR #31 R3 F4 | Second top-level heading at the Panel title's level | Fixed. |
| PR #31 R3 F1–F3, F6 | Stale `aria-controls`, knowledge base beyond page 1, old Panel id, empty help paragraph | No longer reproduce on this base. |
| PR #31 R3 F5 | `companion.close` focus override | `scene-context.ts` is foundation-owned. Not changed. |
| PR #32 R4 F6 | After "no longer exists" the picker still offers that agent | Fixed: the option stays, unavailable, with "No longer exists". Test `p14/an agent found to no longer exist stays in the picker…`. |
| PR #32 R4 F6 | The saved line's icon wraps alone at 390px | Does not reproduce (measured at 390px with "Added Billing Specialist as a parent. Saved."). Not changed. |
| PR #32 R4 F3 | Two concurrent updates both retried at a moved address | No UI path found; not changed. |
| PR #32 R4 F5 | The retry wrapper belongs in `sdk-context.ts` | Item 9; waiting on Fix A. |
| PR #38 | N4, F4 residue, orphan parent | Items 12, 13 and 7. |
| PR #43 | F6, F8 | Items 8 and 10. |

## Acorn gaps confirmed again (0.84.3)

- **ResourceAssignment:** the selected table's minimum width is an inline style with no narrow layout, so the actions column scrolls off at 390px. `inspectable` gives the row a pointer cursor and a keyboard stop but no visible "opens details" cue and no expanded state.
- **Table:** an overflowing table becomes a focusable region, with no visual scroll cue option.
- **ResourceAssignment:** title is always `h3` at `xl`; fixed empty copy.

## Residual risk

- After an unconfirmed first parent that did land, a Config save made before "Check saved parent agents" goes to the agent's own address. Core accepts an update there for any agent; the synthetic Core answers 404 for a specialist addressed that way (foundation resolver), so that path is not exercised.
- After a delete Core answered as done whose confirming read failed, a child that was addressed under the deleted agent keeps that address until a list read succeeds. Opening it before then fails with "Couldn’t load agent details."; the next visit to the list reads again.
- The hold on writers lasts until a read settles the delete. If the lists cannot be read for a long time, the agent's page stays read-only in effect; "Check whether it was deleted" is the way out and says so.
- Attaching a first parent was read from the Core checkout (`7983f3979`), which may not match deployed Core.

## Self-grade

Scored by me against `grading.md` from rendered pages at 1440×900, 1024×768 and 390×844 (screenshots were taken with a scratch spec and are not committed). These are my scores, not a reviewer's.

| Surface | Visual 25% | Workflow 20% | Components 25% | Layout 20% | Clarity 10% | Weighted |
| --- | --- | --- | --- | --- | --- | --- |
| Resource sections (P12, P13) | 90 | 87 | 87 | 86 | 86 | 87.5 (B+) |
| Agent relationships (P14) | 89 | 90 | 93 | 91 | 90 | 90.7 (A) |
| Agents list (availability column) | 91 | 90 | 92 | 88 | 90 | 90.4 (A) |
| Delete section and dialog (P17) | 93 | 95 | 96 | 95 | 93 | 94.6 (A) |

Deductions I applied:

- **Resource sections.** Layout: at 390px View and Remove are outside the visible part of the table (Acorn's table minimum); details now open from the row, Remove does not. Components: View and Remove stack in the 8rem actions column; the title is a 24px `h3` under the page's `h1`. Workflow: after a partial tool change the user reloads before retrying (the row's rule); a failed skill file has no button, only the sentence. Clarity: the component's fixed empty copy. With the Acorn-only deductions set aside, as PR #34 was judged, this is about 95%; as scored it is below the 90% gate, as it was at merge (86.7%).
- **Relationships.** Visual: "Parent agents" renders at 24px under a 14px section heading (Acorn title size). Nothing new at any width.
- **Agents list.** Layout: at 390px the table scrolls sideways and the Available column starts off screen (host table minimum, unchanged). The new read-only value uses the same two-line cell as the neighbouring columns.
- **Delete.** No change to the dialog. The list's "… was deleted." line is unchanged.

Not verified: RTL, forced colors, enlarged text, and approved copy for the new sentences ("Managed by AgentFlow", "Delete not confirmed", the file error, the partial tool notice).

## Follow-ups

- Coordinator: decide the three rows above; update the two README statements.
- Host (Fix A): a non-admin's Retry on the workspace picker; Cancel through a guard dialog omits "were already saved".
- Acorn: narrow layout or a scroll cue for the ResourceAssignment table; a heading-level option.
