# Additional live Prompt Builder QA and form layout fix

Real signed-in Codex browser session at localhost:8086, using the fixed backend at localhost:8016 and isolated local tenant data.

## Live results

| Case | Type | Result | Evidence |
| --- | --- | --- | --- |
| Empty ID and body | negative | pass | Inline errors: Enter a block ID; Add the prompt text this block provides. |
| Uppercase/spaces/hyphen in ID | negative | pass | Identifier remains unchanged and rejected inline. |
| Existing ID collision | negative | pass | A block with this ID already exists; source was not overwritten. |
| Whitespace-only body | negative | pass | Rejected as missing prompt text. |
| Correct blank text and omit description | positive | pass | Error/aria-invalid clear; valid static block stages with empty description. |
| Static blocks cannot select turn/user placement | negative | pass | Inspector offers only conversation instructions. |
| Cancel discard confirmation | negative | pass | Keep editing retains changed body and conversation/user/cached placement. |
| Discard body and placement together | negative | pass | Restored saved template, turn/user/real_time; unrelated staged static block remains. |
| Shared system block edit protection | negative | pass | Soul shows a readability preview; no editable source or placement controls. |
| Required managed block protection | negative | pass | No duplicate or remove action for Goal Guidance. |
| Repeated copy ID collision avoidance | positive | pass | Preview contains custom_qa_ui_validation and custom_qa_ui_validation_2. |
| Fixed-text braces remain literal | positive | pass | All three static bodies retain {{ agent_name }} without substitution. |
| Unsaved source removal leaves copies intact | positive | pass | Confirmation required; source tag disappears, both independently created copies remain in preview. |
| Save and reload independent copies | positive | pass | Second distinct copy persisted with literal text; publish contained only the two expected create mutations. |
| Unsupported template variable preview rejection | negative | pass | HTTP 400 with named unknown variable; prior preview marked out of date. |
| Invalid template save rejection | negative | pass | HTTP 400; draft remains open for correction. |
| Repair unsupported variable and render system context | positive | pass | HTTP 200; supported template resolves in the system message only. |
| Rejected publish is atomic; repair saves and reloads | positive | pass | Failed and successful retry use the same expected revision; corrected create succeeds and survives full reload in conversation/system/cached. |

## Form UI correction

The shared textarea emitted its error as a sibling inside a horizontal field slot, squeezing the editor. The create form now supplies a single full-width field container and a short error beneath the textarea. The error is linked through aria-describedby and clears when corrected. Labels are Prompt text and Description (optional). No shared global styling was changed.

Browser geometry: textarea and error both 326px wide at the default panel size; mobile textarea 291px wide at a 390px viewport, with no horizontal overflow. Error stayed below the editor in both cases.

Information clarity for this bounded create form: 93/100 (A). Primary value/action clarity 19/20 (A+); form scanability 23/25 (A); copy economy/labels 19/20 (A+); non-duplication/consistency 14/15 (A); progressive disclosure 18/20 (A). Scores describe the create form, not the full Agent Builder workspace.

## Verification

17 affected component/workspace tests passed. A temporary mutation removing the error association caused the new accessibility regression to fail; the source was restored and the suite passed. ESLint, Prettier, UI-system validation, test validation, and diff whitespace checks passed. Removed a cosmetic label assertion while retaining optional-description payload coverage.

Verification used local builds and isolated tenant data. No hosted deployment was performed.
