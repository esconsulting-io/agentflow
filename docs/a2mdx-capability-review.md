# A2MDX capability review

This document records the artifact capability inventory and dated live QA checkpoints. Dated sections preserve
what was known at the time; their local test counts and CI status are historical. See the
[active PR review index](https://github.com/esconsulting-io/agentflow/pull/1836) for current delivery verification.
Component availability does not imply that its full authoring, persistence, rendering, accessibility, and export
journey has passed live verification.

## Authoring boundary

Users create a named artifact type from Settings → Artifacts → New artifact → Design in chat. The authoring agent
produces a `draft_artifact_renderer` containing the A2MDX definition and representative example data. The user reviews
the preview and saves the type; runtime instances supply data against that saved definition. Tenant-admin permission
is required to change artifact types. A successful preview alone does not prove saving, agent assignment, or later
instance creation.

The `basic` catalog currently recognizes 40 component names. A2MDX is a bounded declarative renderer, with stable
component ids and flat data bindings. It does not execute authored JavaScript, arbitrary CSS, or application code.

## Current component families

| Family | Components | Actual behavior and limits |
| --- | --- | --- |
| Layout | Column, Row, Card, Grid, Divider | Vertical/horizontal layout, cards, and responsive equal-width grids. No arbitrary positioning or authored styling. |
| Content | Text, Markdown, Image, List | Semantic h1/h2/h3 headings, sanitized Markdown using the shared math/footnote/definition-list renderer, images, and scalar lists. Image defaults to contain; explicit cover provides intentional cropping. Both use a bounded height. |
| Media | Audio, Video | Authenticated native controls, persisted attachment references, contained sizing, and supplied WebVTT captions for Video. No autoplay or invented transcription. Shared metadata validation and live create/edit recovery are verified below. |
| Documents and files | Document, File | Native authored file rows reuse shared download controls. Document opens the shared viewer for PDF/DOCX/XLSX/CSV/TXT/MD/JSON/HTML; File downloads all supported attachment extensions. Metadata loads on action, and the owning artifact scopes access. The eight supported preview formats and original downloads passed live acceptance; see the final Document/File acceptance checkpoint below. |
| Values | Metric | Formatted scalar tiles, including ratios as percentages and explicit currency codes; optional count/sum/average/min/max over supplied rows. |
| Feedback | Status, Progress | Explicit semantic tones and case-preserving status labels. Progress accepts a finite numeric ratio from 0 to 1, exposes native progress semantics, and does not infer status from completion. |
| Events | Timeline | A named ordered list using the shared timeline shell. Up to 100 uniquely identified events with supplied titles, display dates, descriptions, and status/tone. Preserves source order and wording without sorting or inferring completion. |
| Data | Table | Sorting, pagination, optional local formatted-cell search. Flat scalar rows, stable unique row ids, at most 20 columns and 2,000 rows. |
| Charts | BarChart, LineChart, DonutChart, ScatterChart, HeatmapChart | Native bar/line/donut renderers, optional multiple series for bar/line, stacked bars, and scatter/heatmap adapters using the same chart engine and palette. Exact data disclosure and CSV export. Authoring, saving, fresh instance creation, filtering, legend keyboard controls, scatter zoom, and mobile containment have live evidence below. |
| Disclosure | Accordion, Tabs, Tab | Expandable sections and tabbed views. Tabs use first-visit mounting and retained local state; authoring, save, reuse, keyboard navigation, and narrow-width containment have been exercised live. |
| Guided navigation | Steps, Step | Numbered native tabs with Back/Next, current-step status, keyboard navigation and retained visited-step state. Local navigation does not imply validation, submission or approval. See the guided Steps evidence below. |
| Connected controls | Filter | Nested select, search, checkbox, and numeric minimum filters scope a dataset to child tables, metrics, charts, and other data views. Choices are local; source data stays unchanged. |
| Schedules | Calendar | Reuses native month/week/day calendar and meeting-list agenda. Up to 200 explicitly identified timed or all-day events, browser timezone, local detail drawers and filters. Supplied events never fetch connected meetings or create bookings. Agent revisions persist through the existing artifact identity. |
| Boards | Kanban | Ordered, explicitly declared lanes and cards with expandable descriptions, keyboard navigation, local connected filtering, and responsive stacked lanes. Live authoring, saving, assignment, fresh runtime creation, filtering, and a natural-language persisted revision have passed. Direct drag/menu moves now persist with snapshot conflict detection and refresh recovery. |
| Forms | Form, Input | Shared text, multiline, number, select, and checkbox inputs; server-validated durable chat submission and atomic follow-up. Live authoring, saving, fresh runtime creation, submission, automatic agent replies, and desktop/mobile interaction have passed; evidence below. |
| Scenarios | Threshold | Local numeric slider and calculated threshold results. It preserves supplied values; it is not a general formula engine. |
| Navigation/actions | Link, Button | Link navigates. Button with explicit literal action=copy copies an exact bound string using the shared button; it reports success/failure locally. No-action buttons remain disabled. Copy never submits a form, invokes a tool or mutates artifact data. |
| Geography | Map | Local world overview plus free OpenFreeMap Light/Streets detail, up to 200 supplied points, numbered selectable pins, pan/zoom, safe text details and exact coordinate lists. Supports connected search, date-line wrapping and polar locations in overview. No geocoding, routing, clustering or thematic polygons. |
| Diagrams | Native graph component, locally verified | `Diagram` accepts validated nodes and edges with automatic LR/TB layout, branches, joins, cycles, parallel edges, self-loops, pan/zoom, fit, and full node details. Mermaid syntax and specialized sequence/class/ER families remain unsupported. See the native Diagram increment below. |
| Specialized | Ticket | Presentation card. |
| Placeholder | Slot | Displays a placeholder label; it does not implement a general extension/component slot API. |

Source owners: `framework/artifacts/custom_renderer.py`, `framework/artifacts/a2mdx_components.py`, and the companion
SPA's `action-artifacts/a2mdx.ts`, `a2mdx-component-values.ts`, and `components/A2mdxNode.vue`. Map uses the shared
`UI/DataVisualization/Map/SGeoMap.vue`. Legacy `xml-tags/MapTag.vue` remains a location list for address-only tool
payloads; those payloads do not establish coordinates and are not silently geocoded.

## Expansion work still needed

- Continue chart/export fidelity checks. The narrow line/bar endpoint-label defect is fixed with horizontal label
  trimming, exportable SVG alignment, and a readable plot inside a keyboard-scrollable viewport. PNG download remains
  unverified in the in-app browser; a separate diagnostic successfully rendered and encoded the downloaded SVG but
  its plain PNG download link also produced no file. This does not yet establish a product PNG-encoding defect.
- Guided Steps now provide explicit local navigation. Persisted completion, gated progression and richer feedback still require their own explicit contracts; Timeline presents ordered events.
- Connected select, search, checkbox, and numeric-minimum filters now scope supplied rows to child views, with
  bounded metric aggregates. General formulas, arbitrary expressions, and editable persisted inputs remain separate work.
- Continue broader form fidelity checks as additional layouts are authored. Forms use a server-validated `form_submitted` action; arbitrary tool execution remains outside this contract.
- Extend the existing free street maps when required: routing, clustering and polygon/choropleth layers still need
  explicit data and provider contracts.
- Continue preview evidence across artifact families. Semantic headings, image-fit control, and multi-row sample datasets
  are implemented; existing saved examples retain their original data rather than acquiring invented sample rows.
- Extend the saved artifact data-shape contract where additional optional fields or union schemas are required.
  Timeline, Kanban, Calendar, Map, Diagram, and Video captions use their explicit component contracts, including
  declared optional fields. Other runtime rows must match the recursive keys and JSON types in the representative
  example. Keep this limitation explicit rather than silently filling missing values.
- Keep native-component coverage separate from report/document exports, magazine/HTML presentation, motion, audio,
  and tool-produced artifacts. Those existing families still require their own fidelity and lifecycle evidence.

Every increment needs authoritative data preservation, successful live creation, visual and interaction checks at
desktop and narrow widths, relevant regression checks, and critical review. None of this inventory is a claim that
the overall artifact-quality goal is complete.

## Status and Progress live evidence

The app authored and saved `Artifact QA — Delivery Status`, catalog id
`f6ee5ff5-634a-4de5-a7e9-c0ce65503a9d`. Its example remains at 68% with the lowercase status `needs review`.
A fresh chat `conv_7c8478f6b9a4` instantiated `art_3fa97ff50562` at the requested 37%, then a natural-language
revision read the saved content and changed only completion, status, and tone. The same open panel updated to
100% and `awaiting sign-off` in the critical tone. The database contains one instance with the requested six fields.
At 390px the cards stack, the long progress label wraps, native progress remains value=1/max=1, and the document
stays 390px wide. Desktop and mobile screenshots are retained in the QA evidence directory.

This increment also fixed shared artifact-requirement removal cycles, stale model catalogs after agent resource
changes, and missing final-content notifications for buffered renderers. Both backend regressions failed before
their fixes. Focused backend validation passed 237 checks. Earlier retries exposed reference-only revision claims
and invented first-page hashes; the fresh successful run used the clarified instructions and called `read_artifact`
with only the exact artifact ID. This single successful run does not establish reliability across all models.

## Timeline live evidence

The app authored and saved `Artifact QA — Migration Timeline`, catalog id
`97e1c74d-b0fb-49d9-b46e-75a70bcb6b16`, and automatically assigned it to MainAgent. Fresh conversation
`conv_4590c7309f46` created `art_95fa542220e1` with three exact supplied events. A natural-language revision moved
aftercare to first position and changed only its status/tone. Stored JSON matched the expected reordered dataset,
including all event IDs, dates, heading, and description line breaks. Native Chromium accessibility exposed a named
list with three list items. At 390px, every row stayed within its 259px container and all events were reachable by
scrolling; the page stayed 390px wide. Dates use the readable 13px body-small token.

Live inspection caught a global `ol !important` rule adding duplicate numbers/indentation and a typography rule
removing title emphasis. Local scoped styling now preserves the native list semantics, shared timeline rails, and
600-weight event titles. No shared UI guidance change is needed: this follows the existing timeline and typography
contracts, correcting a local collision with the global reset.

The explicit empty state was exercised live, then the populated artifact was restored under the same ID and its
entire JSON compared exactly with the expected dataset. Important limitation: two Gemini follow-ups claimed edits
after emitting only references, despite the revised instructions. Those attempts are failures, not passing lifecycle
evidence. A full-tag replacement through GPT-5.4 restored the data successfully. Confirmed artifact writes and
reference-only revision claims remain a priority for the broader effort.

Timeline validation: 76 backend definition/contract checks and 45 frontend Timeline/indicator/parser checks passed;
duplicate-ID acceptance and reversed-order mutations failed the intended assertions and were restored. Pyright had
zero errors/warnings for the touched backend contracts; the SPA remained clean against its 1,189-error baseline.
UI governance, all 1,052 test-file policy checks, frontend test quality, lint, formatting, and diff checks passed.

Information clarity for the rendered Timeline fixture: **92/100 (A)**. Primary value/action clarity 19/20 (A+),
scanability 23/25 (A), copy economy 18/20 (A), non-duplication 14/15 (A), progressive detail placement 18/20 (A).
Dates and statuses support the scan path; raw IDs stay hidden. The explicit QA explanations are more verbose than a
normal milestone description. This grade applies to the rendered fixture, not the complete authoring workflow or
model reliability.

## Tabs live evidence

The app authored and saved `Artifact QA — Tabbed Portfolio`, catalog id
`97bf00f7-bc0e-4ed3-a858-a77d75a9ef2b`, then created `art_98756ff138eb` in conversation
`conv_fed0a9b46405`. The saved preview and reopened instance started on Scenario at 60%. Within one mounted instance,
the Accounts search retained Atlas across tab switches, and an 82% scenario target retained its value and correctly
qualified only Atlas out of three supplied accounts. The chart was absent before its first visit. The current plot
uses 542px on desktop and a 384px canvas within a 259px scrollable mobile viewport. Persisted content matched all six supplied fields and all nine array rows after
the interactions. Tabs were at least 44px high; keyboard End exposed the full last tab after fixing the shared
navigation's scroll behavior.

Fresh chart instances `art_a316ddcf36e4` (line) and `art_09f5ff7977e7` (bar) completed through the live app in the same
conversation. Their five supplied label/value rows persisted exactly. Real-pointer zoom reduced the visible axis to
October–December; reset restored all five categories. A zoomed line tooltip showed November, 2026 and 81. Zoomed bar
CSV still exported all five full labels and values. At 390px, keyboard panning reached the full plot extent while the
page stayed 390px wide. The downloaded SVG retained start/middle/end endpoint alignment, and the isolated image test
rendered that SVG at 384×300 and successfully encoded PNG data. PNG file download acceptance remains open as above.

Information clarity for this four-tab fixture: **93/100 (A)**. Primary value/action clarity: 19/20 (A+); table
scanability: 23/25 (A); copy economy: 18/20 (A); non-duplication: 14/15 (A); progressive disclosure: 19/20 (A+).
The tab labels distinguish the four jobs, exact chart data is disclosed on demand, and scenario values are explicitly
exploratory. The scenario's count and explanatory sentence repeat meaning; they remain a polish opportunity. This
score does not grade the whole authoring experience or establish PNG-download acceptance. No UI-guidance change is
needed for the focus fix: it enforces the existing keyboard-accessibility behavior in the shared component.

## Confirmed edits and Report table polish

`update_artifact` now gives assigned agents an explicit, hash-checked save path. See `artifact-reading.md` for the
permission, conflict, saved-snapshot, and regression contracts. Conversation `conv_f49b78f8e3e6` verified Timeline
status changes, clearing/restoration, and a built-in Report title edit with four real saved confirmations.

The earlier history projection put bracketed diagnostics beside references in assistant reply examples. The model
copied them into visible prose. Projection now keeps only exact references in assistant text and places historical
type/status/renderability/failure facts in separate system context after the stable system prefix. Transcript,
user text, and literal code examples stay unchanged. Older copied prose is not retrospectively removed.

Fresh conversation `conv_5cde9a776152` created Report `art_3e96bc1105a5`, then changed only its title and South's
adoption from 42% to 43%. Exact persisted comparison proved all other Markdown remained unchanged. It also created
Timeline `art_c9502d110be7`, then changed only status/tone, preserving Unicode and the description newline. All three
edits returned `saved=true`; the open panels updated and the new conversation contains no copied bracket diagnostics.
This is representative Gemini 3.5 Flash evidence, not a claim of universal model reliability. Creation still reset
the selected model, and one creation displayed reasoning text; those separate defects remain open.

Report cells now opt out of the prose-level `overflow-wrap:anywhere`. At 390px, Region/Adoption/Checkpoint remain
whole words, the five-column table scrolls from 0 to 166.5px with keyboard arrows after Tab focus, and the document
stays 390px wide. Desktop rendering and the existing 15 Report capture/export tests passed; PDF downloads were not
retested because the user already confirmed them. Backend history/reference/stream checks passed 188 tests, with a
negative mutation catching reintroduced diagnostics in assistant prose. Ruff/format/diff and SPA ESLint/Prettier/UI
governance passed. Focused Pyright found zero errors and four warnings outside the modified area.

No UI-guidance update is needed: the cell rule restores existing text-readability and scroll-containment behavior.
Connected local inputs and derived views remain a major capability gap; these polish checks do not close the broad
artifact-quality goal.

Report export actions now use one Download menu in the existing panel header, rather than an extra toolbar in the
document body. Renderers publish header actions through the generic canvas/right-panel hosts. A same-artifact cache
refresh retains the actions; selection, rendering failure, and unmount clear them. The shared dropdown consumes
Escape so dismissal returns focus to Download without closing the Report or conversation.

Fresh Report `art_901aced64005` in `conv_5cde9a776152` created successfully with its exact supplied Markdown. Its
header DOCX action downloaded a 36,968-byte document containing the expected title, table values, and Unicode text.
Desktop and 390px menu placement, keyboard opening/dismissal/focus restoration, and switching to Timeline were
verified live. Existing chart-preparation tests now exercise the same header menu contract, including disabled
formats during preparation/download. The refresh regression failed before the watcher fix; removing Escape
consumption failed its real-dropdown regression. All 99 focused Report/header checks passed. PDF printing was not
reopened; the existing PDF regression and the user's earlier successful download confirmation remain the evidence.

## Connected controls and advanced charts live evidence

Connected Portfolio was authored, saved as catalog `86ede3ba-c36a-48b0-a7be-7d6f7baf6df8`, and instantiated as
`art_1953f41ba937` in `conv_ae39081aa372`. Its nested select/search/checkbox/minimum controls filtered three exact
supplied accounts into the expected rows and count/sum/average metrics. Unicode and case-insensitive search, combined
filters, an empty result, and clearing were exercised. Source JSON remained unchanged. At 390 CSS pixels, the page
stayed 390px wide and the shared table's focused scroll region allowed keyboard access to its wider columns.

Advanced Charts was authored in `conv_4a211f1189be`, saved as catalog `511bd7f0-35be-491e-b15d-42feb40ca94d`, and
instantiated as `art_8ed8b0c8f0f3` in fresh conversation `conv_8a25abb08156`. All five supplied rows persisted exactly,
including quoted labels, Unicode, a negative value, and nine-decimal precision. The downloaded line-chart CSV retained
all five labels and both numeric series exactly. A Region filter reduced scatter and heatmap to the three North rows;
the heatmap rendered six cells. Clearing/restoring the source view rendered ten cells and the supplied series names.

Real pointer selection zoomed scatter from x=0.25..6.25 to approximately 1.747..4.707 and changed both numeric axes.
The exact-data disclosure continued to show all five supplied points; reset restored the full plot. Native legend
controls on bar/line/scatter support Enter and Space with pressed state and retain focus through the chart engine's
legend replacement. Heatmap row names remain categorical, rather than being passed through numeric formatting.

Live review exposed and corrected overlapping toolbar/legend controls, weak differentiation between adjacent default
blue series, excessive scatter-axis decimal zeros, heatmap row-label coercion, and lost keyboard legend focus. Shared
chart owners now use a bottom legend, distinct default categorical hues, solid multi-series bars, compact numeric axes,
and one keyboard adapter. Explicit tenant brand palettes and semantic themes retain their existing ownership.

At 390 CSS pixels, the document stayed 390px wide. The 384px heatmap was contained in a 259px focused scroll region;
ArrowRight moved its scroll position to 40px. The line chart's exact-data table fit all three columns within 259px and
exposed every supplied value. Data disclosures now also provide a named focusable region when wider data needs scrolling.
Viewer controls do not modify persisted source content. PNG download acceptance remains open as documented above.

Chart verification: 38 focused chart/palette checks passed. Temporarily removing legend focus restoration failed the
intended regression; restoring it passed. Lint and UI governance passed. The final production build and type check are
tracked in the local QA checkpoint; this evidence does not assert those gates have completed.

Information clarity for this rendered four-view fixture: **92/100 (A)**. Primary value/action clarity 19/20 (A+),
scanability 23/25 (A), copy economy 18/20 (A), non-duplication 14/15 (A), progressive detail placement 18/20 (A).
View labels distinguish the representations, the active Region is visible, and precise values/export stay on demand.
Long category labels are abbreviated on the plot and remain available in tooltips and the data disclosure. This grade
covers the rendered fixture, not universal authoring reliability or completion of the broader artifact-quality goal.

## Forms and actions live evidence

The app authored and saved `Artifact QA — Project Review Form`, catalog id
`0ad930e4-15b0-4051-b926-18b7bf6dd175`, and assigned it to MainAgent. Fresh conversation
`conv_8dde35395a4d` created `art_76aa50bd93cd`. A regular development user submitted required text,
optional numbers (including explicit null), a select choice, checkbox, and multiline text. Each accepted submission
produced one durable action and an automatic agent reply without reloading the chat. Runtime source data stayed
`{"initial_summary":""}`. The final live response preserved `Final review — Québec`, score `2.5`, North,
false, and the exact two-line notes containing quoted text.

The final desktop check used 1280×900; the mobile check used 390×844. Fields stack on mobile, long notes remain
readable, and submission/reset controls remain reachable through the artifact panel's own scroll area. Accepted
text, number, and multiline answers are read-only and selectable, rather than faded disabled fields. Starting a new
response clears the previous values explicitly. Screenshots are retained as `forms-final-desktop.png` and
`forms-final-mobile.png` in the local QA evidence directory.

Live testing exposed and fixed ordinary-chat follow-up refresh and late-loading artifact-catalog rendering.
Follow-up tracking ends only on the terminal assistant reply carrying the accepted action's seed identity. The
server validates the saved definition hash, exact input keys/types, required fields, choices, and numeric bounds/step;
concurrent duplicate submissions return the existing receipt. The action and follow-up outbox are inserted in one
transaction. A real PostgreSQL regression verifies duplicate concurrency, stale views, rollback on outbox failure,
and durable acceptance when the post-commit worker wake fails. No migration is needed.

Validation includes 210 focused backend checks, the real database durability test, 287 frontend integration checks,
and seven final form checks after the read-only polish. Type checking passes against the repository baseline;
production build status is recorded separately in the QA checkpoint. These changes remain local and uncommitted.


## Kanban live evidence

The app saved `Artifact QA — Delivery Board`, catalog id `04c0b5bd-36f1-4f78-9d23-3de28e4fa11f`,
and assigned it to MainAgent. Draft `art_6c45bea5ad06` came from the Settings authoring flow. Fresh conversation
`conv_81778830473f` created `art_baf49a157427` with four supplied cards, including Japanese and French titles,
quoted text, long titles, and multiline descriptions. Connected Unicode search scoped the visible cards while
retaining empty lanes. Keyboard activation expanded card details. Three normal lanes fit the desktop panel;
larger boards retain a focusable horizontal scroll region, and narrow panels stack lanes in declared order. At
390px, the board and its scroll width were both 259px and the document remained exactly 390px wide.

A natural-language request moved the launch brief from To do to Done. Stored JSON matched the exact requested
revision, preserving every other field and the original four-row order. Reopening the panel showed lane counts
0/2/2 and the unchanged multiline description. Screenshots: `kanban-runtime-desktop.png` and
`kanban-runtime-mobile.png` in the local QA evidence directory.

The first Settings generation failed private validation and exhausted its two correction attempts; a retry
produced the valid draft. This is a reliability failure, not a passing first-attempt result. Recorded private
feedback identified a self-closing Filter and an invented `contains` attribute. The authoring skill now lists
Kanban and includes a complete Filter/Kanban example; a fresh attempt with that refreshed skill remains to be
measured. Browser account switching was completed through the normal cached Google login without credential
extraction or an authentication bypass.

Contract checks reject duplicate card/lane identities, undeclared lane references, unsupported fields, non-string
metadata, nested child content, more than eight lanes, and more than 200 cards. Backend validation passed 110
focused checks; frontend board/draft/filter checks passed 19. Deliberately removing lane-reference validation
failed the backend regression, and putting every card in every lane failed the rendering regression; both
mutations were restored and the tests passed. Type checking passes against the existing baseline; touched backend
files have zero pyright errors or warnings. Final build and broader component results are retained separately.

Direct card moves now also support snapshot-checked saves, keyboard/touch menus, native desktop dragging, and
explicit refresh recovery; live evidence follows. UI admin guards now also cover draft save and
assignment; the existing difference between a SPA account role and the server's signed admin permission still
needs an authoritative capability contract before all cross-service permission mismatches can be eliminated.


## Direct Kanban moves and shared save correctness

The existing saved board now exposes native drag and Move to controls. The app persisted menu moves while only
the French card was visible through a filter; database comparison confirmed that all four cards, their order,
Unicode, punctuation, and multiline text stayed exact. A second browser view attempted a conflicting move and
received HTTP 409. Its controls remained disabled until Refresh board fetched the accepted state, then became
usable again. Keyboard activation and native desktop dragging both saved the card successfully on a freshly
loaded board. The final native drag restored the exact original four-card dataset. The 390px view retains shared
move controls inside the artifact panel. Evidence: `kanban-moves-desktop.png`, `kanban-moves-mobile.png`, and
`kanban-move-conflict.png` in the local QA directory.

Moves reuse the generic content PATCH route, now accepting an optional opaque `expectedUpdatedAt` token. It is
compared under the existing artifact row lock. Embedded `expectedVersion` remains available for versioned plans;
the two token forms cannot be combined and neither is allowed with plan operations. User edits now validate,
summarize, and lock against one loaded catalog snapshot, eliminating a schema/policy race between repeated catalog
reads. Round trips stay independent of card count; card iteration performs no database or remote calls. No
migration is needed. Deploy the backend contract before the SPA's new move controls.

Live conflict testing found that board and form code read Axios-style nested status values even though the API
client throws AppApiError with a top-level status. Both now use that canonical contract. Known form rejections
(400/403/409/413) retain user answers and show the appropriate controlled feedback. Raw validation or network
details stay out of the visible feedback.

Validation: 109 backend service/HTTP checks and two real PostgreSQL durability tests passed. The new database
regression proves concurrent saves cannot overwrite each other, stale writes cannot change data, and a catalog
revision aborts persistence. Removing the snapshot guard failed that regression; restoring it passed. The broader
frontend pass covered 117 checks, followed by the strengthened 12-check board pass. Type checking and final build
passed; the production build completed in 50.69 seconds. An isolated test transform deliberately dropped hidden
cards and disabled form status classification: all five intended regressions failed. The normal configuration then
passed all 23 board/form checks without modifying the live source. A mock-only database-identity test was removed; the snapshot integration
and service regression now protect the actual consistency boundary.

A final fresh chat, `conv_f0118a837032`, created `art_75a5d3905b50` using the saved board type. Keyboard menu
activation moved the filtered launch brief from To do to In progress. Stored content exactly matched that one
requested change, including all four cards and their original order; clearing search showed lane counts 0/3/1.
The live screenshot is `kanban-moves-fresh-instance.png`, with an exact-data receipt in `kanban-fresh-proof.json`.

Remaining board follow-ups: measure first-attempt authoring reliability with the refreshed teaching skill and
resolve the cross-service admin-capability mismatch described above. The overall artifact-quality goal remains
active, including geographic maps and the broader artifact-family audit. Calendar/agenda evidence follows.


## Calendar and agenda live evidence

The basic catalog now includes Calendar with label/rows and optional month/week/day/agenda view and date anchor.
It reuses CalendarTag and MeetingsTag through an explicit supplied-data mode. Timed events require real ISO
instants with explicit offsets; all-day start/end use civil dates and an exclusive end. IDs are artifact-local.
Supplied navigation never reads connected calendars; event selection opens the existing local detail drawer, and
empty slots do not open booking. No dependencies, external service calls, or migration were added.

The Settings authoring flow created draft `art_639f9a5c11e1`, saved catalog
`3460b092-ee22-4cd1-b826-b4ab2de270c2`, and assigned it to MainAgent. Its representative example contained one
timed event. A fresh runtime attempt in `conv_3cadfc7a4a55` exposed a real conflict: generic example-shape validation
rejected valid optional fields and all-day records. Private repairs exhausted and the user saw the controlled retry
state; no raw validation detail escaped. The fix keeps root keys and unrelated fields strictly shaped while using
Calendar's explicit, bounded event contract for its bound rows. This rejects unknown event fields instead of
coercing, dropping, or filling values. Other components' representative-shape limitation remains an open audit item.

After that fix, Retry created `art_4dbe2ffe2575` with exactly the four requested events: overlapping timed reviews,
a two-day all-day window, and an overnight handoff. Every stored field, timestamp offset, optional field, and source
row order matched the input JSON. Month, week, day and agenda were inspected live. The native overlap layout works;
week view now includes both overnight segments. Unicode search retained the selected view, event details preserved
multiline notes/location, and navigating to an empty week and back restored the events without connected queries.
The 390px agenda has a 259px body and a 390px document width; full titles and cross-day dates wrap and remain reachable.
The temporary viewport was reset.

A follow-up agent request moved only the review's start/end to 10:00–11:00. The same artifact id persisted and the full
JSON matched exactly that two-field change. Agenda stayed selected and displayed the revised time automatically;
chronological display sorting did not reorder saved source rows. Evidence in the local QA directory:
`calendar-runtime-proof.json`, `calendar-revision-proof.json`, `calendar-runtime-day.png`,
`calendar-runtime-agenda.png`, `calendar-runtime-mobile.png`, and `calendar-event-details.png`.

Live checks also corrected native calendar defects: month navigation from January31 skipped February, month
continuations repeated the prior day's start time, midnight continuations could disappear, the final midnight axis
label said PM, and agenda/details omitted cross-day dates. Calendar query failures now show controlled feedback and
record the failed operation privately. Supplied agenda titles/date ranges wrap rather than truncate at narrow widths.

Verification: 263 backend contract/service/catalog tests and 131 frontend tests passed, including the existing connected
calendar suite and shared date formatting. Pyright reports zero errors and 17 existing service/ORM warnings. Negative
checks detected removal of end-order validation, Calendar-aware persistence, booking isolation, controlled error
copy, continuation labels, and midnight rendering/date formatting; normal checks passed after restoration. Frontend
mutations ran through isolated test transforms, leaving live source untouched. Type checking passes against the
1189-error baseline (down one); the frozen production build passed in 73 seconds.

Information clarity for the verified schedule surface: 93/100 (A). This is a bounded information review, not a
comprehensive grade for all artifact families.

| Criterion | Score | Grade |
| --- | --- | --- |
| Primary value and action clarity | 18/20 | A |
| Row/list scanability | 23/25 | A |
| Copy economy and labels | 19/20 | A+ |
| Consistency and non-duplication | 14/15 | A |
| Progressive detail disclosure | 19/20 | A+ |

No UI guidance update is needed: this extends the established native calendar and chat-artifact body/detail patterns.
Backend deployment must precede SPA support. Rolling back the renderer while leaving Calendar types enabled would
leave those types unsupported by that older client; preserve renderer support or withdraw those types first.
Changes remain local and uncommitted. Geographic visualization and the broader artifact fidelity audit remain open.

Custom MDX teaching bodies are generated from the current saved definition when load_artifact_spec runs, so already-saved Calendar types receive the corrected optional-event contract without rewriting user data or requiring a migration. New saves and type edits use the same builder. This adds no database or remote calls.

A final clean conversation `conv_2f6d2308530b` loaded the current Calendar spec exactly once and created
`art_eb08c0892ecb` on its first attempt, with no private validation repairs. Stored JSON exactly matched all four
original events. The recorded tool response contains the current Calendar row contract, proving this exercised
runtime spec loading rather than only a manually edited fixture. The live agenda screenshot is
`calendar-fresh-instance.png`; receipts are `calendar-fresh-proof.json` and `calendar-teaching-proof.json`.


## Geographic Map live evidence

Map now draws supplied coordinates in the shared SGeoMap world overview. Leaflet 1.9.4 renders local, pinned
Natural Earth land geometry; provenance and licensing live beside the bundled asset in the SPA. Runtime rendering
makes no map-provider requests. The existing address-only MapTag remains unchanged because those tool payloads do
not establish coordinates. Map was already a catalog name; the catalog still has 33 component names.

Map accepts up to 200 actual point objects with finite numeric lat/lng in their real geographic ranges. Optional
label/id fields remain optional, supplied ids must be unique, and unknown fields/children are rejected. Bound Map
and Calendar datasets must be actual arrays; quoted literal template arrays remain supported. Their explicit row
contracts own validation instead of a single representative example's keys. Root keys and unrelated datasets stay
strict. No coercion, invented coordinates, external geocoding, migration, or new request-path I/O was introduced.

Settings authoring created draft art_f552708e1758, saved catalog 2546d3b0-6d1b-4e37-b88e-5ae8f7ee11c0, and assigned
it to MainAgent. The live runtime conversation conv_472f2f50b5fe created art_9a8d853dd8b7 with exactly seven synthetic
locations, including Unicode labels, optional metadata, both sides of the date line, a polar point and literal HTML
label text. Popups use text nodes; the literal image markup created no image/script elements. Exact saved coordinates
and source order were verified independently against the requested JSON.

Live checks exercised mouse and keyboard pan, zoom limits, fit, Enter/Space pin selection, local Unicode search,
empty results and clear recovery, and desktop/390px layouts. Date-line filtering separates neighboring pins across
the wrap; popups show original longitudes. Review fixed clipped polar targets, hidden pins on narrow hosts, unreadable
mobile popups, duplicate list ordinals and abbreviated accessible pin names. Resize fitting preserves a user's camera;
initially hidden maps fit when revealed. The 390px viewport was reset after checking all seven full pin targets were
inside the map. Actual touch gestures were not separately tested.

An agent revision changed only Nairobi's label, kept art_9a8d853dd8b7, preserved every other JSON field and row order,
and retained the active Tokyo search. After restarting the owned backend with the final array guard, fresh conversation
conv_2f4460329600 loaded the current specification and created art_c590c02efb36 on its first attempt, without private
validation repairs. Its persisted data exactly matched the original seven locations. Receipts and screenshots in the
local QA directory include map-runtime-proof.json, map-revision-proof.json, map-fresh-proof.json,
map-fresh-instance.png, map-final-desktop.png, map-runtime-dateline.png, map-runtime-polar.png, map-runtime-mobile.png and map-mobile-popup.png.

Verification: 277 backend tests and 151 frontend tests passed. Process-local/backend and isolated frontend mutations
caught coordinate range/axis errors, missing schema ownership, encoded arrays, unsafe popup HTML, missing accessible
names, hidden-host fitting, date-line wrapping, unreadable selection zoom and unwanted camera resets. Normal suites
passed after these isolated checks; live source was not mutated. Ruff/format, ESLint, UI governance and test policy/
quality checks passed. Focused Pyright reports zero errors and six existing service/ORM warnings. SPA type checking
passes against the 1189-error baseline, down one. The final production build passed with a 6144MB Node heap after the default heap ran out of memory.

Information clarity for this verified geographic surface: 92/100 (A), bounded to the supplied-point overview.

| Criterion | Score | Grade |
| --- | --- | --- |
| Primary value and action clarity | 18/20 | A |
| Row/list scanability | 22/25 | B+ |
| Copy economy and labels | 19/20 | A+ |
| Consistency and non-duplication | 14/15 | A |
| Progressive detail disclosure | 19/20 | A+ |

The SPA product-design rule index now records the shared supplied-geographic-overview pattern and the map engine's
pin/popup accessibility responsibility. Street imagery, geocoding, routing, clustering and thematic polygons remain
unsupported. Nearby points can overlap in a world view; search, zoom and the exact location list provide selection.
This does not establish full fidelity for every artifact family. Backend contracts must deploy before the SPA; an
older client cannot render this geographic behavior. Keep compatible renderer support when rolling back saved types.
All changes remain local and uncommitted; no push or deployment occurred. The broader artifact-quality goal stays active.


## Authoring model selection and fidelity canary

The composer now projects model and reasoning from the agent that will answer, including Settings' pinned
ArtifactAuthorAgent. It shares the existing default-selection logic without mutating another composer's default.
Explicit model/reasoning overrides remain authoritative; a reasoning-only edit pins the displayed model in its
request. This fixes the stale shared-model display/send blocker observed during earlier authoring checks.

The regression uses the real composer, picker and settings store: an unavailable ordinary-chat default cannot block
an available authoring default; explicit choices stay selected when provider access is later lost; reasoning edits
must target the displayed agent model. Isolated mutations of projection, agent resolution and reasoning context each
fail this flow. Existing composer, parent, picker and settings coverage also passes: 334 tests across five files.
Lint, UI governance, test policy/quality and type-baseline checks pass. Production build passes in 2m53s with a 6144MB
heap. This increment changes no backend endpoint, database schema or provider selection policy.

Live Settings authoring created draft art_eb234ee530e8 in conv_8cdb74fd3b62 without a manual model switch. Its initial
response required two private validation repairs and invented helper totals rather than preserving the requested
example dataset. A subsequent exact-data revision, sent after choosing High through the real reasoning menu,
kept the same draft and used GPT-5.4 with high effort in the recorded backend request. It bound status dynamically
and used aggregate metrics over supplied team rows. The revision's example JSON matches the requested data exactly.
Save/assignment/state updates succeeded, producing catalog 35060f08-b2b8-4d77-99c5-f890fae71a0e.

Fresh runtime conv_5f095b0cf704 created art_cf5b35c9d4cb with exactly that JSON: Review ready, completion0.72, and one
Platform, Montréal row with open3/passed18. The desktop and 390px layouts show 72%, both exact metrics and the table;
the document stays390px wide with internal table scrolling. The temporary viewport was reset. Receipts/screenshots:
author-model-runtime-proof.json, author-model-draft-preview.png, author-model-runtime.png and
 author-model-runtime-mobile.png in the local QA directory.

The saved catalog preview initially showed an empty state after Save, then rendered correctly after a clean load.
The draft's lazy module also loaded slowly during concurrent development checks and rendered after reopening.
Its full semantic definition validates. These observations do not establish a missing-data bug; retain them for
cold-loading reproduction rather than adding speculative merging/fallback behavior. First-attempt data fidelity
and the contradictory short Metric teaching description remain open. The broader goal remains active.

No new UI guidance is needed: this enforces the existing agent-owned model and explicit-override contracts.
Information clarity is bounded to model/reasoning decisions, not the whole artifact system:93/100(A): primary19/20,
scan22/25, economy19/20, consistency14/15, disclosure19/20. Changes remain local and uncommitted.


## Controlled client renderer failures

A2mdxArtifactContent previously put the parser exception message directly into its public alert. It now shows
Artifact unavailable with controlled reopening guidance and keeps the original diagnostic in the local console.
The existing invalid-source regression was strengthened: no internal component name or partial artifact may appear,
the diagnostic must be recorded privately, and a valid revision must recover. The original implementation fails the
new assertion; the fixed renderer passes. External telemetry is unchanged: automatic approval review rejected both
an original parser exception and a fixed content-free Sentry event. No rejected command ran and no Sentry code was
added. Explicit approval is required before implementing that monitoring event; do not route it indirectly.

A temporary local visual QA page mounted the actual production renderer and shared styles with invalid source,
then applied a valid revision. The controlled alert and recovery were inspected in-browser. Its file/tab were
removed after verification; invalid content was never persisted. Fresh live conversation conv_74d84a6a6611 then
loaded the saved specification and created art_b4dea1e1c084 with exactly two requested rows, preserved Unicode and
source order, completion0.875, and aggregate open3/passed28. Screenshots:render-error-controlled.png,
render-error-recovery.png and render-error-fresh-artifact.png; independent receipt:render-error-fresh-proof.json.

127 renderer/parser/draft/real-composer tests pass across12files. ESLint, Prettier, UI governance, test policy/quality,
type-baseline and production build checks pass; build2m23s with6144MBheap. Server validation/private agent repairs
remain the primary guard for invalid generated content. This client guard covers renderer failures after that
boundary, including stale-client contracts. It does not claim a new automatic client-to-agent repair channel.
No new UI guidance is needed: this enforces the existing controlled-feedback and shared alert patterns. Changes
remain local and uncommitted; external monitoring approval and the wider artifact fidelity audit remain open.

## Heading semantics and image fidelity

The live calibration preview exposed two distinct heading defects: variants were paragraphs, and their numeric font
size tokens did not exist in the SPA. Text h1/h2/h3 now render native headings using shared heading classes, verified
at 24/20/18px. Other Text variants remain paragraphs; monospace uses the shared body size rather than another absent
token. Image now preserves the whole figure by default (`fit="contain"`), with explicit `cover` for intentional
cropping. Both validators require a nonempty string source, optional string alt (including decorative empty alt),
and exact contain/cover fit values. Image is a leaf; captions and children cannot silently disappear. The existing
image-source policy is unchanged. Failed loads show controlled copy; a source revision resets the failed state.

The authoring grammar, skill and draft prompt document these semantics. The short Metric description now agrees
with the existing aggregate contract, avoiding contradictory instructions to supply a literal value for aggregates.

Live settings flow created draft art_d890b879b306 in conv_2b5765a187aa, saved catalog
cdd45d77-3aa6-4894-b995-2332d54202d7 and assigned it through the UI. Fresh chat conv_5a424b9fd699 loaded that spec and
created art_3d0b19c578bd with exact Unicode headings and byte-for-byte raster source. Desktop1280 and390px checks
confirmed both loaded images, contain versus cover, native heading hierarchy and no document overflow. A deliberate
missing local image revision displayed controlled image alerts; restoring the valid source recovered both images
on the same instance without additional artifacts. Independent receipt:content-fidelity-runtime-proof.json. Screenshots:
content-fidelity-runtime-desktop.png, content-fidelity-runtime-mobile.png, content-fidelity-runtime-missing.png.

172 backend tests and136 frontend tests across11files pass. Focused Pyright reports0errors/0warnings; Ruff, ESLint,
formatting, UI governance and test-quality gates pass. The type check passes against the1189error baseline (down1),
and production build passes with6144MBheap in2m45s. Initial concurrent frontend execution hit timing failures; the
final run passes without changing production behavior or increasing timeouts. Isolated mutations detect missing
image validation (11cases), heading semantics (3variants), default cropping and recovery. Normal source is restored.

The calibration also found an unresolved authoring-boundary defect: generic chat metadata permits a4000character
string, while CustomArtifactAuthoringContext limits description to1024 only at finalization. Draft art_f8c3088f682e
in conv_ee9740694d5e validates as an artifact but cannot save because of its longer description. Preserve it as a
regression fixture; align form and upstream validation before spending generation on an unsavable authoring context.
Do not truncate user content or weaken finalization. The successful flow above uses a concise catalog description
and supplies detailed figure data in the subsequent chat message.

No new product-design rule is needed: shared typography and controlled feedback already own the presentation rules.
Information clarity for heading/image presentation only:93/100(A): primary19/20(A+), scan23/25(A), economy19/20(A+),
consistency14/15(A), disclosure18/20(A). This is not a grade for the broader artifact shell. No migration or additional
I/O; backend validation/teaching must land before clients that author fit. Changes remain local and uncommitted.

## Free-only mapping trial

User constraint: no paid mapping services or paid-tier dependence. The leading trial is MapLibre GL JS6.14.0 with
OpenFreeMap's public styles (no account/key/payment), plus locally served Natural Earth public-domain country
boundaries. The initial standalone trial lives at /private/tmp/artifact-quality-20261014/free-map-trial and localhost8003.
The shared-map integration below now follows that trial; its country overlay and PNG export remain trial-only.

The browser verified world country outlines with synthetic shading, exact four public city markers, Montréal street
detail at zoom13, selectable point popup, style switching that retains data overlays, and keyboard city selection.
A390px viewport shows no document overflow. A generated Tokyo PNG was read from the real export preview, saved and
visually checked with its attribution footer. The in-app browser download event timed out; do not claim the native
file-save path was verified. The trial now presents the exported image and a native Save PNG link. Dark styling also
emits a missing wood-pattern warning and has poor label contrast; Light/Streets are the preferred trial styles.
Screenshots:free-map-trial-world.png, free-map-trial-streets.png, free-map-trial-mobile.png. Actual image:
free-map-export-tokyo.png. These are prototype results, not production A2MDX acceptance or a large-data benchmark.

The additional user-supplied research adds kepler.gl to the shortlist. Its current primary README describes a
React/Redux application built on MapLibre and deck.gl; it is an optional analytical workspace candidate, not a
Vue-native replacement for a small artifact component. Review actual pinned releases before integration: some
export documentation still describes Mapbox-token-based HTML. Reuse deck.gl directly when a concrete analytical
layer requires it. Self-hosted PMTiles is open-source but may add storage/bandwidth/maintenance costs, so it is not
treated as zero-cost hosting. Do not use public OpenStreetMap tile infrastructure as an unrestricted export backend.

Sources checked:
- https://openfreemap.org/ and https://openfreemap.org/quick_start/
- https://openfreemap.org/tos/ and https://openfreemap.org/privacy/
- https://github.com/keplergl/kepler.gl
- https://docs.kepler.gl/docs/user-guides/k-save-and-export
- https://docs.protomaps.com/pmtiles/

### Shared map integration and live acceptance

`Map` now accepts literal `basemap="overview"|"light"|"streets"`, defaulting to the bundled overview. The shared SPA
component pins MapLibre6.14.0 and emits its worker locally through Vite. Only the free OpenFreeMap Light and Streets
styles are configured: no arbitrary style URLs, keys, account, paid tier, or paid fallback. Overview remains Leaflet
with local Natural Earth data. Only one engine is mounted at a time.

A shared dropdown and SButton controls form one compact desktop toolbar. The standalone trial also uses the real
shared checkbox and download button. Each toolbar button is32px; style changes, country-layer toggling and PNG
preview were checked live. Narrow layouts wrap related controls without horizontal overflow. This is not a new
country-layer or PNG-export contract for A2MDX; those capabilities remain in the trial.

Authoring saved and assigned catalog83f6fb9d-d7aa-4a94-bb80-b84b236ee312 from conv_c98982e5e6cc/art_b99168ae8bfa.
A fresh agent-created instance conv_7abf1e0c7992/art_cc45442781de preserved exactly four supplied public city locations,
Unicode/literal labels and source order. Live checks covered street detail, keyboard selection, filtering/empty/
restore, and style changes retaining selection. An existing7-point map also retained its default local overview.
Choosing Streets with a90-degree polar point gives an explicit overview choice and retains every original coordinate;
it does not move or omit the pole. Detailed maps require network/WebGL; failure retains the list and overview choice.

The live390px check found popup clipping and attribution overlap. Popups now have bounded scrollable content,44px
close targets, and measured camera adjustment on explicit selection. Verified geometry keeps the popup inside the
192px-high map and above attribution. Metadata-only refresh does not pan the camera.

Map regression evidence:144 focused backend checks,25 map/shared-menu checks, type baseline and production build
passed; deliberate enum/camera/popup regressions failed their checks. Desktop/mobile evidence and the5-criterion
information review are recorded in /private/tmp/artifact-quality-20261014/map-toolbar-qa.json (toolbar94/100,A).
No additional UI-system rule was needed: existing compact control and artifact-body guidance applies.

A subsequent live agent edit saved an exact same-ID revision but exposed a shared canonical-stream cache defect.
The current correction retains versioned saved snapshots after tool completion and applies them from both normal
conversation stream paths, without new I/O. Automated timeline/store checks and live acceptance now pass. The map label updated without reopening while
filter, Streets style, zoom/pan and popup selection stayed intact; its exact same-ID data was verified. A figure
heading also updated in its open panel while every other field and image source byte remained unchanged. Fresh
creation conv_7db96d1e317f/art_48300df71c22 persisted exactly one new artifact with the supplied data. Reopening the
original conversation displayed its latest saved data. Evidence is in artifact-refresh-*-proof.json and screenshots
under the QA directory. See artifact-reading.md for the contract. All work remains local and uncommitted.

### Authoring metadata limits

Conversation-origin metadata now validates `custom_artifact_authoring` against the same strict model used when
saving a draft: names allow 255 characters and descriptions allow 1,024. This applies to agent requests, direct
tool requests, and explicit conversation creation. Generic origin metadata keeps its existing contract. The SPA
mirrors these limits before starting authoring or saving catalog edits; oversized text remains editable and is
not truncated. Unicode code points count consistently with the Python contract. Longer design requirements belong
in the authoring conversation rather than the catalog description.

Live acceptance rejected a 1,025-character description without starting chat or changing the field. Correcting it
started conv_68a89390fb70; its accepted, trimmed description was 1,023 characters. The generated draft art_b33bb8072632
saved and assigned catalog 2a1c9ea4-6f4f-4f56-ba12-f60a1bd78e3a. Fresh chat conv_09bcaed4473b created art_33ca9f810b26
with exactly the supplied Unicode strings and completion ratio 0.75; the native progress element rendered 75%.
Automated request/form tests additionally cover exact maximum lengths, including supplementary Unicode characters.
Evidence is in authoring-limits-*-proof.json and screenshots under the QA directory.

This prevents new invalid authoring contexts; it does not automatically rewrite previously persisted invalid metadata.
Explicit recovery for the earlier long-description fixture is described below. No new UI rule is needed: existing form validation,
shared controls, and contextual helper-text patterns apply. This increment does not add an A2MDX component.

### Recovering an existing authoring draft

Saving a draft with invalid authoring metadata now returns HTTP 409 with code `artifact_authoring_details_invalid`
and the original name/description fields. Definition failures remain distinct. The SPA renders those fields ahead
of the preview, retains their complete text, and focuses the field needing attention. A user correction is sent as
an explicit optional body to `POST /artifact-types/from-draft/{draft_id}`. Existing clients can still omit the body.
The normal admin and conversation-editor guards run before finalization.

The existing transaction locks the draft and conversation. After both metadata and definition validation succeed,
it saves the catalog entry, corrected authoring context, saved-draft state, and review resolution together. A saved
retry returns its existing catalog ID without overwriting metadata. No schema migration, new read, polling, or
per-record fan-out was added; the correction uses the already-updated conversation row. Deploy the backend contract
before the companion SPA. Rolling back code does not require reverting valid corrected metadata.

The actual failing draft art_f8c3088f682e in conv_ee9740694d5e was recovered from its 1,877-character description and
saved/assigned catalog 28e6a421-4016-4b10-8c79-7e0cede3f477. Exact source, image bytes, sample data, draft ID, and unrelated
origin metadata were preserved; no replacement draft was generated. Desktop and 390px checks verified correction
visibility, focus, readable feedback, no horizontal overflow, and reachable Save. Fresh chat conv_c66abcee9bb7 then
created exactly one instance art_3446011c2274 with unchanged sample data. Both 160×400 images loaded with the original
source bytes; the full figure used `contain` and the intentional crop used `cover`.

Evidence: authoring-recovery-{before,after,live-proof,fresh-database}.json and screenshots under the QA directory.
The focused checks include a real isolated PostgreSQL late-failure rollback, successful retry, and saved-retry
immutability test. UI coverage also verifies assignment failures remain visible after recovery and retry does not
finalize twice. Duplicate UUID/retry unit tests were consolidated while retaining active/inactive catalog cases.
No additional UI-system rule was needed: existing form error, focus, shared-control, and artifact-panel patterns apply.

### Rich report export fidelity

Conversation conv_f7b13b409d00 created one Report, art_0fc4b205c7bb, covering a table, nested/mixed lists, code,
definition lists, a footnote, inline/block math, and Unicode. The saved body matched the fixture apart from its final
newline. A later agent revision changed only the Python fence; every other content field remained exact.
The open panel updated without reopening. At 390px the document stayed 390px wide and the report header retained its
shared download menu.

The actual DOCX download exposed flattened nested lists, bullets incorrectly continuing an ordered list, and
collapsed code whitespace. Exports now use Markdown-it's CommonMark parser with tables, rather than a different
Markdown dialect. Version 4.0.0 was already installed transitively; it is now a direct locked dependency. The unused
Python-Markdown dependency was removed without upgrading other packages. DOCX code handling preserves rendered
code text instead of applying prose whitespace cleanup, including paragraph/list inline-code contexts.

The agent's `save_as_file` PDF path also collapsed code. xhtml2pdf does not implement `pre-wrap`, and its internal
newline handling loses indentation. PDF export now groups separate preformatted lines, preserves blank-line height,
and uses the renderer's character-wrapping mode for long lines. The wrapping mode does not provide Unicode fonts.
Live visual review caught and removed inherited borders between lines. This is an export-only HTML adaptation;
the saved artifact Markdown remains unchanged. Existing resource restrictions and attachment scoping remain intact.

The revised live report downloaded as `Artifact QA — Rich Markdown (2).docx`; its code text retained the exact
indentation, blank line, repeated spaces, and Unicode characters. Both the original and final DOCX were rendered
and inspected. The agent also created PDF attachment 1a89a5b7-89c1-4510-a71e-de5a159965b8 from the current saved
report. Both pages were inspected: the code uses one continuous background, with the requested indentation and blank
line. The 63 focused DOCX/PDF checks pass. Strengthened tests failed before the fixes; process-local removal of code
line grouping, wrapping, and blank-line height each failed its intended regression. No mutation remains in product code.

This is not complete rich-content export acceptance. Both formats still show raw math/footnote syntax and lack
definition-list formatting. The actual server PDF substitutes missing-glyph boxes for Japanese characters. DOCX
retains those characters in its XML, but the headless Word render leaves them blank; visual font acceptance remains
open. The report's Copy code control remains idle after activation and sits outside the existing RichContent copy
handler. These issues remain in the broader goal, alongside diagram support. No native Diagram/Mermaid component
was added in this increment.

The browser PDF menu opened a native print request that could not be controlled through the available browser tools.
The owned QA tab was closed and the persisted conversation reopened in a fresh authenticated tab; no login was needed.
Native print/save acceptance for this rich fixture remains unverified. The agent-created server PDF is a separately
verified export path, not evidence for native browser printing.

Evidence is retained under /private/tmp/artifact-quality-20261014/report-*. Repository lock/lint/format checks and
targeted type checking pass (two existing PDF-result annotation warnings). The broader verification process is still
running repository-wide Pyright; its subsequent CI unit shard has not started. Do not treat that pending process as
a passing full gate. All changes remain local and uncommitted.

### Markdown code-copy interaction

Report code blocks previously rendered a copy control without a click handler. Chat, Report, A2MDX Markdown, and generic Markdown displays now delegate to the same copy handler, with shared code-block presentation. Successful writes show “Copied”; denied/unavailable clipboard access gives retry feedback. Regression checks exercise the rendered controls and preserve Unicode, indentation, repeated spaces, and blank lines.

Live report `art_0fc4b205c7bb` in `conv_f7b13b409d00` showed the successful clipboard-write feedback after reopening the saved report. At 390px, the document stayed 390px wide and the code-copy target stayed 32px. Browser-session clipboard inspection returned an empty string, so exact OS clipboard contents remain unverified; exact payload is asserted at the clipboard boundary in component tests. A2MDX and generic Markdown live creation checks remain pending for this increment.

Live A2MDX follow-through: authored `Artifact QA — Code Notes` in `conv_b5e2169dada1`, previewed draft `art_e657f039acf3`, and saved/assigned it to MainAgent through the app. A fresh user chat `conv_d3697ead5b4f` created `art_7fe2d9a6c1bc`; its rendered code exactly matched `if ready:\n    print("東京")\n`, and its copy button showed “Copied.” One malformed authoring payload was repaired privately before presentation. The first save request aborted; reopening the same draft and retrying saved successfully.

Fresh-chat streaming remains an open finding: the UI reported “Stream Format Error” alongside aborted requests while backend generation successfully persisted the artifact. Reload reconciled it. Diagnose transport cancellation versus parser failure before claiming a clean E2E experience. Copy regression tests: 35 passed. SPA production build passed in 3m28s with existing chunk/external-font warnings; test-policy/UI-system gates passed. Final type-check rerun and full backend verification are still pending.

### Transport interruption and persisted artifact recovery

The live code-note check exposed a client transport error being displayed as “Stream Format Error” while the backend successfully persisted an artifact. The SSE reader now reports read failures separately from parsing/consumer failures without changing the original rejection. Chat classifies those failures as connection problems, rather than asserting that the model or stream format is invalid.

A synthesized client error also previously counted as root completion and suppressed the backend recovery probe. Read failures now allow the existing probe to run. If the backend is still active, the existing durable recovery stream retains ownership; if it confirms an idle run, chat fetches the canonical timeline once. This restores either a completed answer/artifact or a genuine saved backend error without submitting a second agent request. Cancellation and competing-send guards remain in the existing recovery path. The added request cost is bounded: one timeline read after a failed transport and confirmed completion, with no new writes, migration, or per-record I/O.

Regression evidence uses an actual errored `ReadableStream`, rather than pretending that a mocked parser rejection is a reader failure. It verifies the connection category first, then exact canonical replacement for both saved success and saved agent-error cases, with one agent request total. Related SSE/chat/error/conversation tests pass (194). Two older diagnostic assertions were corrected to retain backend metadata while keeping raw internals out of the initial and rerendered user-facing error.

Live normal creation after the repair produced `art_897fda851118` in `conv_d3697ead5b4f`, without reload or a visible alert. Its rendered code exactly preserved `Café, Québec — 東京` and four-space indentation. This is live creation acceptance; controlled failed-reader recovery is verified by the regression above, not by a claim that the intermittent live interruption was deterministically reproduced. Final type/build checks are recorded in the QA checkpoint.

### Diagram inventory before expansion

Before the native Diagram increment, there was no Diagram/Mermaid entry in the A2MDX component allowlist. The SPA already had MIT-licensed Vue Flow 1.48.2 core/background/controls/minimap packages, but no artifact renderer consumed them. `AgentFlowDiagram.vue` is a configuration host, not a reusable graph renderer. The increment below reuses Vue Flow through a separate shared graph component.

The [Vue Flow guide](https://vueflow.dev/guide/) documents custom nodes/edges, selection, pan and zoom. Its [layout example](https://vueflow.dev/examples/layout/simple.html) explicitly states that automatic layout needs a separate layout engine and uses Dagre. That layout requirement must be addressed before promising polished author-generated flowcharts.

[Mermaid's usage documentation](https://mermaid.js.org/config/usage.html) covers a much broader syntax family, including flowcharts, sequence, class, state and entity-relationship diagrams, rendered as SVG. It is an alternative for breadth, not an existing repository dependency. A new text-diagram integration would also need a concrete pre-presentation validation/repair boundary; validating the containing JSON is insufficient to prove the embedded diagram syntax renders. Do not silently substitute an error block for a valid authored artifact or claim node/edge graph support covers all those distinct diagram families.

The next implementation should explicitly define the supported diagram data/syntax, layout ownership, safe rendering, accessible data view, viewport/update behavior, and export fidelity, then verify draft authoring, saving, fresh instances, updates, and long-label/mobile examples in the app. This inventory does not mark diagram support implemented.

Final recovery checks: 194 related tests, the existing SPA type baseline (1189 known errors, one improvement), test-policy/UI-system validation, and the production build (2m54s) passed. The broader backend full check remains separately active and is not represented as passed.

### Confirmed next report defect: footnote document ownership

With the rich-report conversation and report open together, the live DOM contains two `fn1` targets and two `fnref1` references. Clicking the report's `[1]` link changed the URL to `#fn1` and selected a target outside `.report-artifact`, in the chat transcript. Evidence: `report-footnote-collision-before.png`. The installed `markdown-it-footnote` renderer accepts `env.docId`, but `getMarkedContent()` currently passes only `renderOptions`. The fix must give each rendered document/segment a stable owner namespace and verify links/backlinks remain inside that owner; hiding footnotes or changing authored Markdown is not a fidelity fix. This defect is confirmed and not yet repaired.

### Footnote ownership repair and live acceptance

Markdown now uses the existing footnote plugin's document namespace. Mounted Report, A2MDX Markdown, and generic Markdown displays supply a stable Vue-generated owner; report segments add their own suffix. Other Markdown callers receive independent DOM namespaces through the existing client-ID helper, including its supported non-crypto environment path. Authored content is unchanged.

Regression checks verify unique targets across simultaneous documents, repeated-reference back links, and stable report/A2MDX/generic targets during content updates. Existing code-copy and report/chart checks remain covered. The initial duplicate-target test failed before the repair; the updated suite passes 94 checks, including rendering without `crypto.randomUUID`. The type gate passes against the existing baseline. Final production-build/policy results are in the QA checkpoint.

Live `art_0fc4b205c7bb` now targets its own report for both forward and back navigation, with zero duplicate footnote IDs across the open conversation/report. At 390px, navigation remains inside the report and the document stays 390px wide. Fresh A2MDX artifact `art_648a94f2e33e` in `conv_d3697ead5b4f` contains two references to one note; its second reference and second back link both select targets inside that artifact panel. Read-only database comparisons confirm exact fresh Markdown and unchanged existing report content. Screenshots: `report-footnote-owner-after.png`, `report-footnote-backlink-after.png`, `report-footnote-owner-mobile.png`, `a2mdx-footnotes-fresh-after.png`.

Remaining related limits: report Markdown is parsed separately around chart fences, so a reference and definition on opposite sides of a chart still need a whole-document parsing correction; that behavior is not claimed fixed by ID isolation. Server DOCX/PDF footnote/math/Unicode fidelity remains open.

### Next live regression: unavailable inline previews for a valid custom type

The same live check visibly shows “Artifact preview unavailable.” in chat even though the custom artifact panel renders successfully. Console evidence identifies `custom_artifact_c48cbb662d3a4b43b78939d573491e7a` as unknown in `composeStructuredParts.resolveArtifactMarker`, for persisted `art_648a94f2e33e`. This is a separate confirmed defect, not a successful creation UI state. The parser checks the API-loaded type registry; investigate its loading/invalidation lifecycle rather than loosening the marker contract or substituting a generic success label. Its complete causal chain is not yet established.

### Catalog presentation repair

The chat renderer and both auto-open consumers now load the canonical metadata required by presented artifact markers. A loaded catalog refreshes when it lacks a requested type; concurrent consumers share the request. A bootstrap request that predates the type can trigger one shared follow-up. Genuinely missing types stop after that bounded refresh and retain the controlled unavailable notice. Code examples do not load catalogs, and strict marker/type validation remains unchanged.

Regression checks reproduce both stale loaded metadata and missing consumer-owned loading before the fix. The combined 286 checks pass, including 50 concurrent consumers, 20 consumers waiting on an older bootstrap, missing-type termination, loading-to-card transition, and chat/Agent Lab auto-open. The SPA type gate passes against its existing baseline; production build (2m19s), test-policy and UI-system checks pass. No new endpoint, dependency, migration, or backend write was introduced.

Live cold settings authoring loaded the runtime catalog, showed “Custom artifact draft,” and rendered Unicode content correctly. Saving and assigning `Artifact QA — Catalog Refresh` produced type `custom_artifact_31eeb32b5f3d48cea9dd51f3997f4c5d`. Existing conversation `conv_7e8669387f0c` then created `art_1e0ba7e1bba7` with a visible inline card and auto-opened preview, without an unavailable notice. Read-only storage verification confirms the exact requested Markdown. Evidence: `catalog-cold-authoring-after.png`, `catalog-live-refresh-after.png`, and `catalog-live-proof.json` under the QA directory.

The cold authoring capture contains one catalog XHR plus its CORS preflight. The later chat event buffer was truncated, so its exact total request count is unverified; bounded coalescence is established by regression checks. No manual reload was used during the creation request, although development HMR may have occurred. An earlier request using only a new type's label led to a model clarification; that alone does not establish a backend assignment/cache defect. The broader backend gate remains in repository-wide Pyright and is not reported as passed.

### Report references across chart boundaries

Report Markdown is now parsed as one document before document-level chart tokens are separated for the existing Vue chart renderer. Footnote definitions and reference-link targets therefore resolve across charts, with one shared numbering/notes section. Each rendered HTML section keeps the shared document environment and existing sanitizer. Nested fenced examples remain literal code; they cannot accidentally become charts. The shared Markdown renderer retains its existing entry point for other consumers.

PNG metadata stamping now identifies real document-level fences with the installed Markdown parser, rather than matching backticks inside examples. Capture indices stay aligned with rendered charts, including tilde/longer fences. Untouched text remains byte-identical; only a chart receiving new capture metadata is rewritten. There is no new dependency, endpoint, storage schema or backend write path.

The report utility test now uses the real Markdown renderer instead of a fake paragraph wrapper. The cross-chart regression failed before the implementation because only two of three references resolved. It now verifies all forward/back targets, exact Unicode note text, one notes section, and a reference-style source link spanning the chart. A former cosmetic “no real chart” case was replaced with a real nested-fence example; capture stamping has a separate round-trip integration assertion. Related report, Markdown, chat and A2MDX checks pass (212), and the SPA type gate passes against its existing baseline. Final build/policy status is recorded in the QA checkpoint.

Live `art_a1d255568e33` in `conv_f7b13b409d00` renders the native bar chart between evidence sections, three references to two notes, and the source link defined after the chart. Forward/back navigation stays inside the report, with zero duplicate footnote IDs. Targets remain stable after an in-place agent update. At 390px the page remains 390px wide and the chart fits the available report column. A clean reload also verified switching between the new saved report and existing rich report `art_0fc4b205c7bb`; the latter retains its exact indented Unicode code, two math expressions, and footnote. A stale panel state observed during development HMR did not persist after that clean load; no speculative panel fix was made.

Read-only storage verification confirms the saved update exactly matches the requested Markdown. Initial creation omitted one terminal LF; `update_artifact` preserved it. The XML text-field parser currently strips outer whitespace, which is a candidate cause to reproduce before changing its field contract. Do not describe initial authoring as byte-perfect. Evidence: `report-document-forward-after.png`, `report-document-backlink-after.png`, `report-document-desktop-after.png`, `report-document-mobile-after.png`, and `report-document-storage-proof.json` under the QA directory. Server DOCX/PDF footnote/math/Unicode fidelity remains separately open.

### Creation-time whitespace preservation

The existing attributed-field parser regression now includes meaningful leading indentation, repeated spaces, blank lines, Unicode, nested inline markup, and a terminal LF. It failed before the fix: the generic XML text-field parser stripped both the first indentation and final newline. The parser now uses trimming only to recognize an empty field; nonblank values remain byte-identical. Partial and final parsing agree. Existing draft-email normalization remains owned by its domain-specific path. This changes newly parsed values without rewriting existing artifacts or introducing a schema migration.

The related parser, streaming and interrupted-revision checks pass (174). The existing UI-icon contract also passes (3) after changing the artifact-update tool's unsupported `file-text` value to the canonical `description` key used by reports. No compatibility alias or additional test was introduced for that metadata correction.

Fresh live report `art_3d4b99118bb2` in `conv_f7b13b409d00` was authored through XML fields after restarting the owned QA backend. Read-only storage verification confirms an exact match to the requested JSON: four leading spaces, two spaces after `return`, blank lines, Unicode, and the terminal LF. The browser renders the initial indented block as code. A subsequent `update_artifact` revision retains the same ID and exact requested content; its text updates in the open panel, with no new browser warning/error during that run. Evidence: `whitespace-live-after.png`, `whitespace-live-update-after.png`, `whitespace-storage-proof.json`, and `whitespace-update-storage-proof.json`.

### Backend verification scope correction

A separate bounded diagnostic established that the long-running Pyright gate discovered 23,746 files, including `.worktrees/prompt-preview-contract/.venv` installed packages. The configuration now excludes that local worktree and nested `.venv` directories. The original local process was stopped only after this scope error was proven, and the full profile was rerun. Lock, repository Ruff/format, Pyright (zero errors; 905 warnings), and the single Alembic head pass.

The CI unit selection initially failed collection because the local bootstrap preloads the production `prompts` namespace while default pytest imports try to load test modules under the same name. The same selection is now running with the supported `--import-mode=importlib` argument. This is a local verification adaptation, not a claim that an unmodified hosted workflow passed. The unit-shard result and remaining serial/database verification must be tracked separately in the QA checkpoint. No hosted CI, approval, merge, or deployment is claimed.

The first completed unit selection reported 13,686 passes and four failures. Three retained obsolete assertions that raw compare-variant or preflight errors should reach public chat. Those assertions now require controlled wording while retaining exact exception types, failure classification, root/variant identity, failed-run status and secret exclusion. The preflight regression also verifies that persisted error copy matches streamed copy. The two affected modules pass 150 checks. An isolated test-process mutation removed internal-error wording projection; all three updated regressions failed for the intended raw-message exposure, without changing the running backend or leaving a source mutation.

The fourth failure detects an ignored local credentials-only directory as an importable namespace; it does not establish shipped customer code. The directory and its contents were preserved and not read. Verification is continuing from a temporary snapshot of tracked and nonignored source, using the same unit selection and import mode. A hash comparison confirms all 2,566 copied source/configuration files match the working checkout. This tests the customer-neutral distribution boundary without weakening its assertion or deleting local data. Final results remain in the QA checkpoint; the serial/database shard is still required.

Unit selection follow-through: the temporary snapshot received a local Git index (no commit) for packaging checks, and its environment now matches the CI unit job's absence of database variables. The affected setup checks pass (45). The main selection passes 13,678 cases; its 12 remaining failures were sandbox-denied socket/cache access. A targeted permission retry passes all 12 without source changes. JUnit reconciliation proves these are exactly the failed cases, with zero skipped cases: all 13,690 selected unit/component checks pass across the main run and retry. This is not represented as one uninterrupted execution or hosted CI.

The full serial/database/security selection completed against separate disposable PostgreSQL/Redis instances on 55493/56392: 2,455 passed and seven failed. Five failures concerned older raw-error expectations; those cases now pass in focused current-source checks. Two involve unrelated MCP catalog changes and remain unresolved. The broad gate has not been rerun and remains red. These services are distinct from the live QA app's 55492/56391 services; the live artifact fixtures remain preserved. The broad run used the earlier clean-source snapshot, so subsequent changes have separate focused evidence. Explicit `HTTPException` details still follow the existing authored API contract; reviewing which producers may expose internal detail remains separate from the unexpected-exception paths fixed below.

### Report chart capture and export fidelity

Live export testing found three defects: server-side fence matching interpreted literal chart examples as charts;
ApexCharts mutated the authored series and invalidated the capture hash; and capture during the entrance animation
saved axes without bars. DOCX and PDF now share document-level Markdown-it fence rendering, preserving literal
examples and accepting backtick or tilde chart fences. The SPA hands ApexCharts a deep copy of the authored spec
and disables chart animation for deterministic snapshots while retaining tooltips and other interactions.

Capture metadata is app-owned: `_rendered_png_file_id` identifies the attachment, and `_rendered_png_spec_hash`
records the versioned authored-spec hash. Both metadata fields are excluded from that hash. A saved image is reused
only when its capture hash matches; legacy images and changed specs are captured again when the report opens.
There is no database migration. Server-only export of an unopened legacy report still uses its existing attachment;
it does not independently regenerate charts. Both header export actions wait for capture and persistence, and browser
PDF additionally waits for cached chart-image downloads.

Fresh report `art_27f2c143c163` and repaired existing report `art_6672fc3f983a` preserve their authored content exactly
apart from those two capture fields. Actual downloaded DOCX and agent-generated server PDF contain one complete
chart and the unchanged literal example. Visual inspection and image geometry verify values 12/18 with proportional
bar heights 251/376. The live tooltip reports Q1 Revenue: 12. At 390px, the chart measures 241px and the page stays
390px wide. Evidence is in `/private/tmp/artifact-quality-20261014/chart-snapshot-*` and
`chart-capture-repaired-geometry-proof.json`.

Focused verification: 65 backend export tests and 49 SPA report/chart tests pass; backend target types report zero
errors/warnings; the SPA type baseline, final production build, test policy and UI-system checks pass. Negative
mutations detect lost literal fences, ApexCharts mutation of source data, animation-enabled snapshots, trusting legacy
capture IDs, and premature cached-image PDF readiness. Native browser print/save was not repeated for this fixture;
the exported server PDF was inspected separately. Server math/footnotes, Unicode font coverage and DOCX theme
alignment remain fidelity work. Existing UI-system guidance covers this increment; no new design rule was needed.

### Direct execution failure projection

Two direct-tool exception paths bypassed the shared classifier: run finalization and execution-part completion saved
raw exception text. Both now use the existing `_error_info` boundary, matching direct sub-agent behavior. Unexpected
tool/sub-agent HTTP 500 responses also use the classifier's wording instead of the terse `Internal error` string.
Machine error types, request correlation, failed status, original raised exceptions, durable completion and lease
cleanup remain intact. No API shape, status code, persistence schema, query count or retry behavior changed.

Existing API, approval and database tests now distinguish controlled public copy from retained internal diagnostics.
They still protect rejection of malformed approval outcomes, the post-approval authorization recheck, preserving one
partial assistant segment and tenant isolation. Current-source verification passes 130 unit/API checks and all four
real PostgreSQL streaming-persistence checks. Ruff passes; targeted typing reports zero errors and the same two
pre-existing warnings. Isolated negative projections fail all seven strengthened public-copy assertions; the two
newly corrected persistence paths also have before-fix failing tests. These mutations never changed the live backend.

A one-shot local fixture raised `QA_INTERNAL_DIRECT_EXECUTION_DETAIL` during direct-tool preparation. The real
Tools UI displayed the controlled retry message, the saved failed run contained controlled copy with `RuntimeError`
and its tool request ID, and the internal diagnostic remained in the backend log. Normal authentication and durable
persistence were active. The fixture was removed by restoring the normal QA backend; the same read-only tool then
succeeded, and a fresh agent-created recovery report rendered successfully. Evidence is under
`/private/tmp/artifact-quality-20261014/direct-error*`. The visual report check additionally exposed missing list
markers, addressed by the shared presentation increment below.

### Shared Markdown list presentation

Reports, native A2MDX Markdown blocks and generic Markdown results now opt into the same list CSS. It restores disc,
circle and square markers at successive unordered depths, decimal numbering, logical indentation and nested-list
spacing. Report/generic duplicate spacing rules were removed. An existing global `ol !important` override was moved
to a base-layer default so component and Markdown styles can own their indentation without another override.
Native Kanban/timeline lists do not opt into the Markdown class. Markdown parsing and persisted content are unchanged.

Fresh report `art_a77ecae57e86` and reused authored type instance `art_2a3329079d40` preserve identical source,
including three unordered levels, mixed nested lists, ordered start 7, Unicode, a long wrapping label and footnotes.
Live reports and A2MDX show the intended markers, 24px indentation and steps 7–9. The existing recovery report also
shows its previously missing bullets. Report mobile verification keeps a 390px page without horizontal overflow.
The generic Markdown component was separately mounted with real app CSS in a temporary QA page; its lists also
render correctly, but this is component evidence rather than a generic-result production-route journey.

All 68 existing Markdown/report/A2MDX checks pass; the type baseline, production build, UI-system and test-policy
checks pass. No CSS-string unit test was added: parser behavior is unchanged, and actual computed styles plus
screenshots provide the regression evidence for the original marker failure. Existing rich-content list styling is
the established pattern; no new UI-system rule is needed. Evidence is under
`/private/tmp/artifact-quality-20261014/markdown-lists-*`.

The actual header DOCX download exposed another export defect: steps 7–9 restarted at 1–3, addressed below. The
same render still shows the previously recorded CJK
font and server footnote gaps. A2MDX Markdown heading hierarchy also exposed a shared typography gap, addressed below. The export gaps are
pending work, not accepted equivalence between live and exported artifacts.

### DOCX list numbering and continuations

Each authored ordered list now gets a concrete Word numbering instance referencing its existing built-in style,
with its own start override. This preserves a non-default start, allows a later list to restart independently, and
keeps nested counters independent of their parent. It follows the existing
[OpenXML start-override contract](https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.wordprocessing.startoverridenumberingvalue?view=openxml-3.0.1).
Text after a nested list uses the existing continuation paragraph style, avoiding an extra bullet or number.
There is no new dependency, migration, API shape or I/O; the change stays inside the synchronous DOCX list walker.

The style/count-only ordered-list test was replaced with checks of actual exported numbering references, starts,
independent counters and text order. Its richer mixed-list case also replaces the redundant shallow nested-list test.
The existing continuation-order check now proves that both ordered and unordered tails have no second marker.
All 66 DOCX/PDF checks pass; Ruff/format pass and targeted typing reports zero errors/warnings. Before-fix cases
fail, and isolated counter mutations separately detect forcing starts to 1 and reusing a counter between lists.

The existing list-layout report was re-exported through its real header DOCX menu and now renders 7–9. Fresh agent
creation `art_678c36c24663` preserves exact Markdown containing parent 7–9, nested 3–4, independent 1–2 and zero-based
0–1. Its actual downloaded DOCX renders all four sequences on one page, with an unnumbered continuation after the
nested sequence. Both downloaded files were rendered and visually inspected; extracted rendered labels agree with
the visual result. Evidence is in `/private/tmp/artifact-quality-20261014/docx-numbering-live-proof.json` and the
corresponding rendered pages. The existing three-level built-in style limit, DOCX theme alignment, Unicode font
coverage and server footnote/math gaps are not resolved by this numbering change.

### Shared Markdown typography

Report, A2MDX Markdown and generic Markdown bodies now share token-based semantic presentation in
`markdownPresentation.css`. This replaces duplicated report/generic rules and supplies the heading hierarchy missing
from A2MDX's bare `prose` class. Headings use the existing app sizes/weights, links use semantic colors and underlines,
and quotes, definitions, inline code, tables, math containers and footnotes receive consistent spacing. Code-block
controls keep their existing shared presentation. Native component trees do not receive the Markdown body class.

The existing A2MDX list fixture's h2 changed from body-like 16px/400 to 18px/600. Fresh authored instance
`art_9ee68a88fa3f` and fresh report `art_9e1d4272682a` preserve the same supplied Markdown through creation and
same-ID edits: six heading levels, Unicode, links, a quote, definitions, wide data, inline/display math, copyable code
and footnotes. Live checks verify 20/18/16px heading hierarchy, 12px supporting footnotes, code-copy feedback and
artifact-scoped footnote navigation. With a genuinely unbroken reference, tables scroll inside their host: at 390px,
the A2MDX table is 225px wide with 984px content and the report table is 267px wide with 984px content; each page
remains 390px wide. The real generic Markdown component was also checked separately in a temporary QA page,
including a 358px table with 1046px content at the same viewport; this is not a production-route generic-result test.

The first same-ID edits saved correctly but left both development panels stale. Reloading and then repeating a new
edit from cleanly loaded views updated both panels in place without reopening. The earlier stale-session observation
is retained with cause unconfirmed; no speculative runtime refresh patch was added. Final saved contents match the
supplied source exactly.

All 70 existing Markdown/report/A2MDX/code-copy checks pass; the SPA type baseline, production build, formatting,
UI-system and test-policy checks pass. This presentation-only change adds no CSS-string unit tests: the original
heading failure and correction were measured in the actual browser. The accepted reuse rule is now recorded in the
SPA's artifact archetype and rule index. Evidence is under
`/private/tmp/artifact-quality-20261014/markdown-typography-*`. Server export typography, Unicode fonts, footnotes/math,
deeper DOCX nesting and missing native diagram components remain separate work.

### Native Diagram increment (local QA, 2026-10-16)

`Diagram` is a generic core component, not customer content. The complete contract lives in
`skills/artifact-authoring/references/a2mdx-grammar.md`; both the drafting prompt and authoring skill teach it.
It binds one graph object containing nodes and edges. Backend validation rejects invalid identities, missing endpoints,
duplicates, unknown fields, invalid presentation values, and graphs over 100 nodes/200 edges before persistence.
Only Diagram-bound example objects may retain multi-node topology; unrelated example arrays retain the existing
one-representative-item rule. Runtime optional graph fields are owned by the explicit component schema.

The SPA's thin A2MDX adapter lazy-loads shared `SGraphDiagram`. Vue Flow supplies the read-only viewport; Dagre lays out
nodes and routes directed/undirected edges. Shared buttons, slats, empty/loading states, and an alert own their usual
presentation. The existing agent configuration diagram is not repurposed. No external service, paid API, migration,
new HTTP shape, or extension source pin is required. Whole-graph fit includes routed connections, node details expose
full supplied text, and a keyboard-accessible node list navigates large graphs. Zoom/selection are local state.

Live defects found and corrected:

- Vue Flow's read-only node wrapper disables pointer events. The graph node wrapper explicitly restores them, while
  `nodrag`/`nopan` keep node actions separate from viewport panning. A real click failed before the fix and opened
  the exact node detail region afterward; keyboard activation also passed.
- Dagre 3.1.1 produced detached self-loop geometry. A minimal independent reproduction confirmed it. The exact
  2.0.4 release is pinned instead; LR/TB tests now require every edge endpoint to touch its actual source/target node.
- Valid authored IDs such as `constructor`/`toString` collide with the engine's object-key namespace. Private Dagre
  keys are namespaced; persisted and Vue Flow identities remain exactly authored. Real-engine tests cover this.
- A 0.05 zoom floor prevented Fit diagram from fitting a 100-node chain. The lower floor now fits the supported
  maximum at desktop and 390px. At overview scale, use the node list to focus a readable individual node.
- String marker types created duplicate global SVG arrowhead IDs across diagram views. Object marker definitions
  now use Vue Flow's instance-scoped IDs and the shared edge-color token. A real two-viewport component test failed
  on the duplicate IDs before the fix, then passed. Live Horizontal/Vertical views reference distinct marker IDs,
  and the directed arrow remains visibly present after switching views. The current string-ID `useVueFlow` API
  replaces its deprecated options-object form.

Local acceptance evidence is under `/private/tmp/artifact-quality-20261014/diagram-*`. The authoring chat created
and saved `Artifact QA — Native Diagrams` (`custom_artifact_51679b2f67ab43e4866cac9d4dd55b56`) through the real app,
then MainAgent created `art_e3702ba7e0f8` with four nodes/seven edges. Exact database comparison passed. Updating that
same instance added a fifth node and eighth edge while retaining the selected Vertical tab, node details, and exact
pan/zoom transform. The private generation-repair loop rejected an invalid initial candidate before chat presentation
and produced the successful instance; no raw validation error appeared in the chat.

Fresh `art_c21f386e66e1` preserved all 100 nodes and 99 edges exactly. Actual DOM geometry proved every node fitted
inside the desktop and mobile canvas; page width/scroll width were both 390px. All 100 node-list controls existed,
and keyboard selection focused the first and last nodes with their full supplied Unicode labels. Empty graphs
show the shared empty state with disabled viewport actions. Preview and live artifacts use the same viewer.

Validation: 170 backend diagram/custom-renderer/calendar/map tests and 64 frontend diagram/parser/content/draft tests
passed. Backend targeted Pyright reported zero errors/warnings; frontend type checking passed against its unchanged
1189-error baseline. UI/test policy checks passed. Negative mutations caught disabled topology checks (3 failures),
removed limits (2), removed client identity validation (1), and ignored direction (1). The detached-loop and reserved-ID
regressions each failed in both directions before correction. These are local checks, not hosted CI or deployment.

Rollout must deliver the SPA consumer before the backend begins advertising Diagram. Rollback must retain a reader
for saved Diagram definitions; do not silently substitute another artifact type. This increment does not add diagram
editing, file export, Mermaid parsing, specialized sequence/class/ER syntax, arbitrary render code, or external writes.
Server DOCX/PDF font, math, and footnote fidelity and the broader artifact inventory remain open goal work. The earlier
broad backend gate still has two unrelated MCP reconciliation failures; this increment does not claim a green full gate.

The final fresh identity fixture `art_1d34a65c35fa` also passed exact persistence comparison. Its live Vue Flow nodes
retained IDs `constructor` and `toString`, its edge retained ID `constructor`, and pointer selection opened the
correct full detail region. The final production build passed in 52.42s, including the current instance-ID API and
scoped marker definitions. The final type check remained clean against the existing baseline. UI/test policy checks
covered 128 changed source files, 45 changed product Vue files, and 1062 Vitest files. The multi-instance and layout
tests passed again after the API-call update (9 cases). Headless SVG-marker tests do not prove physical geometry;
the separate live fit, pan, selection, and SVG checks provide that evidence.

Information clarity for the new Diagram surface: 92/100 (A): primary value/actions 18/20 (A), scanability 22/25 (B+),
copy economy 19/20 (A+), non-duplication 14/15 (A), progressive detail 19/20 (A+). Large graphs necessarily show a
compact overview; full readable labels/details and keyboard node-list navigation remain available. This is not a
comprehensive accessibility certification or a system-wide product-design grade. No new UI guidance rule is needed:
the component composes existing artifact-body ownership, shared controls, and progressive detail patterns.

### Report footnotes: live export verification (2026-10-16)

The shared server Markdown renderer now uses the maintained `mdit-py-plugins` footnote parser (locked at 0.6.1).
DOCX retains numbered end notes, superscript references (including repeated-reference captions), Word-safe internal
bookmarks, separate note paragraphs, and external links. The inline walker is shared by headings, ordinary text,
quotes, list items, and table cells so those references survive each context. Literal code and unresolved note
references stay literal. This matches the browser's document-end notes; native Word page-bottom footnotes are not added.

PDF named destinations now support reference and return navigation. The PDF library discards automatic markers in
multi-paragraph list items; the footnote print adapter explicitly prints each number and preserves paragraph blocks.
Return links use readable `Back` labels because the default arrow glyph rendered as black squares. A CSS-only attempt
restored numbers but merged note paragraphs; the final regression checks both numbers and physical paragraph breaks.

Fresh reports `art_959ff441d58a` and `art_992f196cd8fe` preserved the exact supplied Markdown in local QA persistence.
The latter's header DOCX downloaded successfully after the final backend restart. The live agent generated PDF
attachment `0a6ac1fa-c24e-4ce3-8624-5801b27aeab3` (5554 bytes); its actual stored bytes, not just a helper-generated
fixture, were retrieved from isolated QA storage, rendered, and inspected. Both one-page exports show numbered notes
and separate paragraphs. All eight PDF internal links resolve to real page destinations. Evidence lives under
`/private/tmp/artifact-quality-20261014/footnote-live-final*`; exact source comparison is in `footnote-source-proof.json`.

All 68 DOCX/PDF tests pass after mutation restoration. Nine isolated test-process mutations each fail for the intended
regression: parsing, Word destinations, superscripts, paragraph separation, table references, PDF destinations, visible
note numbers, PDF paragraph separation, and readable return labels. Targeted Ruff/format and Pyright pass; lockfile
validation resolves 229 packages and Alembic reports one head. These checks do not establish a green current full gate
or hosted CI. The earlier two unrelated MCP reconciliation failures remain outstanding, and the new dependency still
requires the broader current verification pass before delivery readiness.

Live authoring also exposed two open usability gaps: creating a report and immediately exporting it required a second
message because the saved artifact ID was unavailable during generation, and `save_as_file` displayed file metadata
instead of a download card. Server PDF font coverage, math, general loose-list numbering, browser-print parity, diagram
exports and specialized diagrams, and the remaining artifact inventory stay open. The overall goal remains active.

### Downloadable file artifacts (2026-10-16)

`save_as_file` now persists one tool-owned `saved_file` artifact and returns its exact ID in `artifact_ids`, alongside
the existing attachment fields. The model can present that reference using the established artifact-reference protocol.
The shared attachment materializer used by outbound drafts and report-header downloads still returns only attachment
metadata; it does not create an extra chat artifact. A message context is required before export I/O begins. File content
is validated through one shared strict schema, separate from the discovery module to avoid duplicate registration.

The SPA's inline renderer composes the existing artifact chrome, simple `SSlat`, icon-only `FileThumbnail`, `SButton`,
authenticated attachment download API, file-size formatter, and blob-download helper. It never constructs public storage
URLs. Pending downloads disable the control; failed downloads retain a retryable, nontechnical error. Catalog samples
cannot trigger a real download. Below 320px of card width, the action moves beneath the identity; a scoped brand-color
focus ring makes keyboard focus visible. The enclosing chat owns scrolling and chrome. No new reusable UI rule is needed:
this follows the existing inline-artifact and shared-control guidance. The pre-existing absence of a focus treatment on
the shared primary button is handled only within this new surface; a broader button-system change remains separate.

Fresh conversation `conv_2bdb0ddea707` created report `art_cf1e80294f25`. Ordinary PDF and Word requests then produced
`art_98badffa3192` and `art_236f4f53f096`, both displayed as native file cards without user-specified markup. Both card
buttons downloaded the actual files; PDF text, DOCX paragraphs, attachment ownership/size, and the report's last update
preceding both exports were verified. Enter also triggered a real PDF download. At 390px viewport/page width, the card
kept the filename readable in two lines and placed Download below it. Evidence is `saved-file-live-proof.json`,
`saved-file-final-desktop.png`, and `saved-file-fresh-mobile.png` under the QA evidence directory. This fresh report used
an informally quoted escaped-newline request, not an exact JSON fixture; do not claim exact requested Markdown fidelity
from it. The earlier exact multiline footnote reports remain unchanged and separately verified.

One older conversation still printed metadata on its first natural export request despite receiving the new artifact
ID; an explicit reference then rendered and downloaded correctly. The fresh conversation succeeded for both formats.
This is evidence of the supported presentation path, not a deterministic guarantee of model compliance in every history.
Directly authored content tags receive their ID after the model's response. The subsequent `create_artifact` increment
below adds an explicit save path when another tool needs the new artifact's ID in the same turn.

Local checks: 120 focused backend tests (file export, icon contract, DOCX/PDF, outbound auto-attachment) and 17 SPA tests
(file behavior and native previews) pass. Removing the returned file-artifact reference fails the strengthened backend
round-trip test; isolated frontend mutations downloading the wrong attachment or hiding download failure each fail.
All production sources were restored and the focused tests passed again. Targeted Ruff/format/Pyright, SPA lint,
type-check baseline (1189 existing errors), UI/test policy checks, and final production build (55.16s) pass. These do not
replace the outstanding broader current backend gate or hosted CI. The new work adds constant per-export artifact
persistence through the existing service and no per-row I/O, API route, migration, or customer-extension seam. Deliver the
SPA consumer before advertising the new backend result; retain a reader for already persisted file artifacts on rollback.

## Same-turn creation, export, and attachments

`create_artifact` saves complete content for an assigned, LLM-authored artifact type and returns its real ID and content
hash only after persistence. Conversation write access and the runtime resource policy remain authoritative. Internal,
tool-owned, and unassigned types are rejected. The ordinary content-tag path remains available when no downstream tool
needs the ID immediately; agents must not duplicate a tool-created artifact with a second content tag.

Streamed creation and tool creation now share `AuthoredArtifactContent`: email composition defaults, generated-tool
validation, and outbound attachment preparation have one owner. Attachment lists are bounded at 100 before lookup or
materialization. Existing documented filename and structured attachment inputs remain supported. Arbitrary custom
artifact data named `attachments` is preserved without attachment I/O. ArtifactAuthorAgent retains its explicit read-only
tool selection; this tool is a normal-agent default and a new-agent recommendation, not a forced tenant assignment.

Live conversation `conv_2bdb0ddea707` created report `art_ebe1058f20bf` and PDF file card `art_419b5025d5ea` within one
root run. Persisted Markdown matched the exact multiline footnote fixture; the actual downloaded PDF retained both
notes and eight internal navigation links. Custom Diagram `art_933581146549` preserved the exact supplied JSON,
including reserved-looking IDs, Unicode, and an empty graph; vertical layout and node details worked in the panel.
An intentionally incomplete report call failed privately, then the agent corrected it once and saved
`art_9f2166e907d9` with the exact body and intentional final newline. No invalid report was presented.

Report `art_f9c935edb7e0` was then created, exported to Word, and attached to unsent email `art_7b7c1cd27091` in one run.
That agent chose an explicit `save_as_file` call, so this case alone does not prove reference auto-materialization.
A separate live call created `art_4b194154eb7e` with the raw `{art_id, format:"docx"}` input and no export tool call.
The server resolved it to a conversation-owned 36,730-byte Word attachment with the exact expected paragraphs; no extra
saved-file card was created. The email panel displayed the attachment. Neither draft was sent, scheduled, or opened in
Gmail. Evidence is `create-artifact-live-proof.json`, `create-artifact-attachment-proof.json`,
`create-artifact-auto-attachment-proof.json`, and their screenshots/files under `/private/tmp/artifact-quality-20261014`.

Focused creation, streaming, export, assignment, icon, and progress checks passed 276 tests before broader verification.
Seven isolated mutations detected removed write access, assignment, policy, persistence-before-confirmation, attachment
limit, carrier routing, and generated-tool validation. Broader verification caught a saved-file empty-preview bug and
missing shared fixture; those are corrected. The existing empty-preview contract and a filename-preservation regression
cover the fix. The full serial result must still pass before claiming the backend gate is green.
The final unit snapshot produced 13,714 passes and 12 sandbox-permission failures (a loopback test socket and the
public-suffix cache). All 12 exact failed selectors passed with the required permissions; runtime/test hashes matched the
creation checkpoint, with only later documentation changes at that point. The focused restored suite passed 118 tests; removing empty-preview
handling or replacing the filename with a generic label each failed its intended regression. Targeted Pyright reported
zero errors/warnings. The correctly configured serial database gate completed with 2,460 passes and two failures in the
existing MCP catalog reconciliation tests. Both assert that the whole global catalog contains only their fixture tools,
but the provisioned tenant also contains bundled tools. The failures are at `test_mcp_catalog_reconciliation.py:318`;
unrelated MCP edits are preserved and the full gate is not green. The earlier run lacked CI's budget/runtime URLs and
tenant-test opt-ins and is not a valid product acceptance gate. This broader snapshot predates the PDF increment below.
No new route, migration, provider, or dependency is introduced by this creation tool. Rollout must retain the saved-file
SPA reader before exposing exported file cards; disabling the new tool stops new tool creation without deleting saved
artifacts. This increment does not establish fidelity across every remaining artifact family or every model.

## PDF list numbering and pagination

Server PDF export previously omitted markers from loose Markdown lists. The native PDF engine also mishandled
zero-based starts and could lose markers when the first text was bold or linked. Shared Markdown rendering now marks
parser-generated lists; the PDF adapter prints their decimal/bullet labels explicitly while retaining paragraphs and
nested indentation. Raw HTML lists retain their existing renderer path. List endings retain explicit print spacing.
Section headings stay with their following content, and the first paragraph of a multi-block list item stays with its
next block, avoiding a marker stranded above its explanation. This is a print adapter, not a change to saved Markdown,
browser list semantics, or DOCX numbering.

Live report `art_d88dca60fd0c` in `conv_2bdb0ddea707` exactly matches the requested fixture, including starts at 7, 0,
and 3, nested items, blank lines, indentation, and the final newline. The same agent run created downloadable PDF card
`art_d49559f46742`. Its real 3,688-byte download was inspected on both pages: every number remains visible, hierarchy
and continuation paragraphs remain clear, and the final heading, bullet, and explanation move together onto page two.
At a 390px browser viewport, the page stayed 390px wide; the report's 325px container had no horizontal overflow and
the source list starts rendered correctly. The viewport was restored afterward.

Evidence under `/private/tmp/artifact-quality-20261014`: `pdf-lists-live-proof.json`, `pdf-lists-live.pdf`, both
`pdf-lists-live-*.png` page renders, and `pdf-lists-live-desktop.png` / `pdf-lists-live-mobile.png`. The broad creation
gate above predates this PDF change; 161 focused export, creation, and preview tests passed on the final source.
Five isolated mutations removing marker preparation, start preservation, Markdown-list annotation, continuation
grouping, or heading grouping failed their intended assertions; the restored focused checks passed. Targeted Pyright
had zero errors/warnings, and repository-wide Ruff/format plus diff checks passed. No new dependencies, database I/O,
migration, API route, or SPA build change is involved. Unicode font coverage, math rendering, arbitrary HTML print
styling, and the remaining artifact inventory are still separate open fidelity work.

## Realistic sample datasets for user-authored artifacts

Custom artifact definitions now accept multiple sample rows. Generic arrays require a nonempty first item to declare
their recursive shape; every later sample row retains its keys and JSON types. Numeric JSON values remain numeric,
booleans do not become numbers, and null does not infer a union. A later nested array can be empty when the first row
already declares its item shape. Runtime row counts remain independent of sample counts. Calendar, Map, and Diagram
datasets use their existing explicit component schemas instead, allowing valid empty datasets and optional-field
differences. Existing 65,536-byte UTF-8 data and component-specific row limits remain enforced.

The implementation reuses the runtime shape validator during authoring rather than adding a second inference system.
Authoring instructions and generated teaching prompts now describe multi-row samples and variable runtime counts.
No routes, migrations, dependencies, or database round trips are added. Existing one-row definitions remain valid.
The SPA already renders the full example object and needs no new data-shape code. Older backends can render the saved
runtime format but still reject multi-row draft finalization; keep the new validator available while accepting those
writes during rollout or rollback.

The first live type `38d68c4b-115c-4e39-8f7b-72e73a397986` retained all three sample rows exactly, but the author changed
one column label from `Reviewed cases` to `Reviewed Cases`. This is a recorded source-fidelity failure, not byte-perfect
success. The authoring skill now explicitly preserves supplied definitions, including label casing. A fresh authoring
conversation `conv_18148e5ee71e` produced `art_a7fdc1bf743c` with the entire requested definition unchanged, then saved
catalog type `d556d5e1-e46a-4e31-b156-9c47a27b4c6f` (`Artifact QA — Full Sample Preview`) and assigned it to the agent.
Its chart and searchable table preview retained Café, Québec / 東京 / Lagos with values 37 / 75 / 100. This single
successful recheck does not establish deterministic exact-source compliance across models and histories.

Fresh runtime conversation `conv_4ac495718a1a` created `art_ce28ad17dc54` with four different rows, including a true zero,
Unicode, explicit IDs, and source order. It also created `art_88538212e91e` with an intentional empty array. Both saved
payloads matched the requested JSON exactly; the catalog's three-row examples and complete source stayed unchanged.
The actual CSV download preserved all four rows and values. Table search selected 東京 only; numeric descending sort
produced 99 / 68 / 42 / 0, and clearing sorting restored source order. Chart wheel zoom and reset worked. At 390px,
the page stayed 390px wide, and a keyboard-focusable 259px plot viewport exposed the complete 384px chart via horizontal
scroll (0 to 125px). The normal viewport was restored afterward.
The native table also retains a readable 375px layout inside its 259px mobile scroll region; keyboard panning reaches
the remaining column (0 to 116px). Search at mobile width preserved the accented region label and exact value. This
uses the existing named, focusable horizontal-scroll pattern; it does not claim both columns fit simultaneously.

Live empty-state inspection found an unconditional `Try clearing a filter` hint when no filter existed. That hint is
removed; the existing shared empty state now states only `No chart data`. No additional component, error state, test
mirroring copy literals, or UI guidance rule was needed. Existing chart/filter workflow coverage exercises empty data.
The default custom-type status still displays Draft for completed instances; that separate lifecycle-label question
remains open rather than being silently changed during this data-contract increment.

Evidence under `/private/tmp/artifact-quality-20261014`: `multirow-first-catalog-proof.json` records the initial casing
deviation; `multirow-catalog-proof.json` proves the exact fresh definition; `multirow-runtime-proof.json` proves both
instances, the unchanged catalog, and CSV contents. Screenshots include `multirow-exact-preview.png`,
`multirow-runtime-desktop.png`, `multirow-runtime-mobile.png`, and `multirow-empty-desktop.png`.
`multirow-runtime-desktop-final.png` is the stable restored desktop view; mobile table checks are retained in
`multirow-runtime-mobile-table.png` and `multirow-runtime-mobile-table-right.png`.

Checks: 218 focused backend tests and one PostgreSQL atomic-save/retry test passed; five isolated mutations caught
the one-row restriction, missing shape checks, lost component ownership, truncated persistence, and a weakened UTF-8
byte cap. Additional mutations reject incorrectly disallowed nested empty arrays and lost empty-component schema
ownership; restored checks pass. Validator Pyright has zero errors/warnings; the teaching-prompt module has zero errors
and seven pre-existing ORM typing warnings. The SPA's 25 chart/artifact tests, 1,189-error type baseline, lint/format,
1,063 test-file policy checks, UI governance (132 source / 46 Vue files), and production build (49.83s) pass. Broader
unit/serial evidence above predates this increment; the two unrelated MCP fixture-isolation failures remain unresolved.

Post-change information clarity for this chart/table fixture: **90/100 (A)**. Primary value/action clarity 18/20 (A),
scanability 22/25 (B+), copy economy 18/20 (A), non-duplication 13/15 (B+), progressive disclosure 19/20 (A+). The chart
supports comparison, the table supports exact values and search, and data/CSV detail is on demand. Fixture summaries
repeat row-count information, long chart labels require the table or data disclosure, and mobile data views require
horizontal panning; those limit the score.
This is a bounded fixture/copy assessment, not a grade for every authoring or artifact lifecycle.

## Mixed optional Timeline and Kanban rows — 2026-10-16

Timeline and Kanban now reuse the existing component-owned dataset mechanism already used by Calendar, Map and
Diagram. Their explicit validators own required/optional row fields in both authoring examples and runtime content.
Previously, generic first-example shape validation could reject legitimate mixed rows before the component checked
them. Empty examples are valid, while root keys, unrelated data types, unknown row fields, unique identities,
Timeline tone/status dependency, row limits and exact Kanban column references remain strict. No schema migration,
new dependency, data conversion or fallback was introduced. Existing instances are not rewritten; reverting the
ownership change would again reject mixed optional rows on later validation.

Fresh live authoring saved catalog `95d7f464-7d36-4874-bae1-5bf97223845a` from draft `art_bac8f06437f0`
(conversation `conv_4e36de831092`). Source and example JSON match the supplied fixture exactly, including Unicode and
line breaks. Each dataset combines a detailed row with a minimal row. Fresh runtime creation through `create_artifact`
in `conv_58f4edf070ac` produced `art_4f190d84c835` with reversed source order and exact supplied data. Moving the minimal
Tokyo card from In progress to Done persisted only its column change, retaining absent optional fields and the other
card's complete metadata. Detailed card disclosure works. At 390px the board lanes stack inside a 259px region with
no horizontal overflow; normal viewport restored. No SPA code changed in this increment.

Evidence: `/private/tmp/artifact-quality-20261014/optional-rows-{draft,runtime}-proof.json`,
`optional-rows-preview.png`, `optional-rows-desktop.png`, and `optional-rows-mobile.png`.
Checks: 200 focused backend tests pass. Removing component ownership in an isolated test process makes all four
strengthened mixed/empty Timeline/Kanban cases fail; restored execution passes. Targeted Ruff/format and diff checks
pass. Targeted Pyright reports zero errors and seven existing ORM typing warnings. Broad gates were not repeated for
this narrow validator change; the earlier two unrelated MCP integration failures remain unresolved.

## Diagram runtime teaching contract — 2026-10-16

Saved custom Diagram types now expose `DiagramGraph.model_json_schema()` through the existing dynamically rebuilt
`load_artifact_spec` teaching body. Previously, Diagram bypassed generic example shape validation correctly, but its
teaching body still told the model to retain example field shapes without exposing the graph exception. The new
section identifies the bound graph keys, allows different topology/optional fields and empty graphs, and states the
unique-id and endpoint-reference invariants that JSON Schema alone cannot enforce. The schema is derived directly
from the validator; no parallel schema, migration, validation relaxation or persisted content rewrite was added.

Fresh existing-type creation in `conv_f38733f00d66` produced `art_6be36971a267`. Read-only storage verification proves
the spec result delivered to the agent includes the exact current schema and that the create tool input and saved
content equal the supplied three-node/two-edge fixture. Minimal nodes/edges, mixed optional details, explicit
`directed:false`, Unicode, LF and an empty secondary graph are retained. Horizontal/vertical tabs, pointer details,
keyboard node focus, Fit diagram and empty-state controls work. Evidence:
`/private/tmp/artifact-quality-20261014/diagram-spec-runtime-proof.json`, `diagram-spec-runtime-fixture.json`, and
`diagram-spec-vertical.png`. The initial full-graph view still scales labels too small in the 540px split-panel canvas
(observed horizontal scale 0.409); zoom and full details are available, but initial readability remains open polish
work. This is not claimed to meet the full design-quality objective yet.

The 30 existing spec-loading, Diagram-validation and custom-save tests pass. No prompt-text assertion was added;
validator behavior is already covered, and the actual spec result plus exact live creation provide the prompt
integration evidence. Targeted lint/format and diff checks pass; targeted Pyright reports zero errors and seven
existing ORM warnings. Broader gates were not repeated for this teaching-only change. Authoring skill copy also
removes the remaining stale statements that excluded Timeline/Kanban from explicit component contracts.

## Diagram readable initial view — locally verified, 2026-10-16

`SGraphDiagram` now separates reading from the explicit whole-graph overview. Compact graphs fit normally at no more
than normal text scale. When a full fit would scale below 0.85, the initial view fits the first supplied node and
anchors it along the authored LR/TB direction. Pan/zoom and Fit diagram remain available, including the 100-node
overview. The first supplied node is not inferred to be a semantic root. Keyboard node focus uses 0.15 padding instead
of 0.5 so the selected node remains readable on a narrow screen. Graph data, authored direction, catalog contracts,
persistence and dependencies are unchanged. The companion SPA chat-artifact archetype records this reusable pattern.

Fresh three-node instance `art_d515aa70310e` and compact instance `art_6f2a166fa1b0` were created through the live
`create_artifact` flow in `conv_f38733f00d66`. Saved content and tool input equal their supplied fixtures exactly;
prior instances remain unchanged. The compact view displays one centered 224x112px node at scale 1, preserving
Unicode, description and tone. At 390px, the three-node view starts at scale 1 inside a 259px canvas. Enter brings an
off-screen review node into view at scale 1.00446 (225x112.5px), with its complete details and connections. Panning
works. A new inspection of saved 100-node `art_c21f386e66e1` confirms readable scale 1 on opening and all 100 nodes
inside the canvas after explicit Fit (scale 0.00936852). Normal browser sizing is restored.

Evidence under `/private/tmp/artifact-quality-20261014`:
- `diagram-readable-persistence-proof.json` and `diagram-readable-compact-persistence-proof.json` prove exact creation
  and unchanged previous content.
- `diagram-readable-mobile-final-proof.json` and `diagram-readable-mobile-focus-final.png` prove final phone focus.
- `diagram-readable-compact-browser-proof.json` and `diagram-readable-compact-desktop-final.png` prove compact centering.
- `diagram-readable-large-final-proof.json` proves current 100-node entry and explicit overview behavior.
- `diagram-readable-final-source-hashes.json` identifies the verified source files.

Do not use the earlier `diagram-readable-browser-proof.json` as final acceptance evidence: it captured mixed viewport
states and the old focus-padding weakness. The final files above supersede it.

Verification: all 32 selected graph/artifact cases pass across the main run and the exact failed-table retry, not one
uninterrupted green run. That existing table case timed out at 5s under concurrent host pressure; its unchanged isolated
retry allowed 15s but finished in 2,999ms. The three real-engine host cases pass again after the test-only public-name
lookup cleanup and after the isolated negative mutation. Restoring the old initial-fit behavior fails both host widths;
restoring old keyboard-focus padding fails the phone case while desktop passes. Projection tests cover 3/100-node
LR/TB chains at 259/540px and compact centering. The host test waits for paneReady and supplies browser ResizeObserver
measurements, so the engine's temporary default zoom cannot satisfy the assertion prematurely.

Targeted lint/format, test policy (1,063 files), UI governance, diff checks, production build and the current type-baseline
gate pass (1,189 known-error baseline; one existing error fewer). The production build took 30m54s; a native stack
sample showed Tailwind source scanning, and no configuration change or alternate build was substituted. The earlier
compiler was deliberately stopped after a test-only source snapshot change; replacement gate session 36581 exited 0.
This does not represent hosted CI or make the previously recorded unrelated MCP integration failures green.

Live verification also exposed separate startup failures: models/settings sometimes timed out, the chat temporarily
showed an empty new-chat state, and one model-configuration transition returned HTTP 400 before generation. Settings
retry/reload eventually restored the saved conversation; read-only actor-continuity checks confirm the same owner for
all three successful turns. A created artifact was found intact in storage before any creation retry, avoiding a
duplicate. The compact instance was then opened and visually verified normally. These startup/recovery findings remain
open broader-goal work; they are not claimed repaired by the Diagram increment.

Bounded initial-view information clarity: 90/100 (A): primary value/action clarity 17/20 (B+), scanability 23/25 (A),
copy economy 18/20 (A), non-duplication 14/15 (A), progressive detail 18/20 (A). Supplied content is readable, Fit/zoom
controls are quiet, and full text/topology detail stays on demand. Wider graphs require panning; labels become small
when explicitly fitting a large graph. This is not a complete grade for every artifact or lifecycle. The broader goal,
including the remaining export fidelity and component inventory, remains active. No commit, push, merge or deployment.

### Model selection during catalog reconciliation

Automatic removal of an unavailable saved chat-agent selection used the same store action as an intentional agent
switch. That action also reset explicit model/reasoning overrides. A deferred-catalog regression crossing the real
picker and settings store reproduces loss of an intervening explicit choice; the separate picker/store tests had
mocked away this interaction. Automatic cleanup now has a named store action that preserves explicit overrides while
persisting the cleared agent selection. Intentional agent switches retain their reset behavior. Backend validation
still rejects model-change provenance without the applied model. This is a demonstrated producer race consistent with
the earlier HTTP 400; the historical failed request was not captured, so its exact cause is not claimed proven.

The regression fails before the fix (High becomes Low), then all 41 selected picker/settings/authoring-flow tests pass.
All 52 existing backend configuration-validation tests pass unchanged. Scoped ESLint, test policy, diff checks and the type-baseline gate pass (1,189 known errors; one existing error fewer).
Live chat `conv_f38733f00d66` successfully creates `art_f4c30aa0d1cf` after selecting GPT-5.4 High. Its tool input and saved
content exactly match the supplied synthetic JSON, the tool completes on `openai/gpt-5.4`, and the persisted configuration
event records High. The native node renders and opens its details normally. A subsequent ordinary chat turn after
selecting Low returns the requested response without an error. The asynchronous stale-selection race itself is proved
by the deterministic regression, not artificially injected into the live session.

Evidence: `model-reconcile-before.log`, `model-reconcile-after.log`, `model-reconcile-backend.log`,
`model-reconcile-live-proof.json` and `model-reconcile-artifact-live.png` under the local QA directory. No UI guidance
update is needed: this repairs existing selection semantics without introducing a new visual or interaction pattern.
Startup timeouts and broader export/component work remain open. No commit or deployment.

### HTML Canvas: live creation, responsive rendering, disclosure, export and revision

A fresh `html_canvas` instance, `art_ee5317177151` in `conv_f38733f00d66`, was created through the live agent from an
exact synthetic editorial brief. The complete saved content and `create_artifact` input match the supplied object,
including the 3,619-byte HTML document, CSS, SVG, Unicode and line breaks. The expanded view renders the two-column
brief, three metrics and SVG trend. At 390px the document has client/scroll width 390px, the content cards stack into
one 350px column, and the metric values remain exactly 68%, 12 and 3. Enter and Space toggle native Review notes;
the full notes remain reachable on the phone layout. These are native disclosure controls, not JavaScript filters.

The real header download produced `/Users/justinswansburg/Downloads/html-canvas-qa-launch-review.html`.
Removing only the expected inserted CSP meta tag yields the exact supplied HTML bytes. The downloaded document retains
`script-src 'none'`; security policy is not removed to make the visual check pass. This fixture uses no external fonts,
images, geocoding, scripts or network-backed data. It does not prove those other content contracts.

A subsequent live `read_artifact` / `update_artifact` turn changed the visible metric to 72% and the status to Ready for
review. The saved content equals exactly those two string replacements; the static trend, review-note example value,
all other bytes, title and source summary remain unchanged. There is still exactly one HTML Canvas instance in this
conversation. Both the original chat card and the new reference render the new values without a page reload. The
expanded revised artifact still opens its notes with Enter. No production source change was necessary for this fixture.

Existing verification: 11 HTML Canvas frontend cases and 34 backend HTML-safety/tool cases pass. The existing frontend
case stubs the iframe; the real browser supplies the missing rendering and native-disclosure evidence. No duplicate test
was added to restate browser/native `<details>` behavior. Evidence under the local QA directory:
`html-canvas-fidelity-proof.json`, `html-canvas-fidelity-content.json`, `html-canvas-fidelity-revised-content.json`,
`html-canvas-fidelity-desktop.png`, `html-canvas-fidelity-mobile.png`, `html-canvas-fidelity-mobile-notes.png` and
`html-canvas-fidelity-revised-desktop.png`.

Bounded fixture information clarity: 91/100 (A): action clarity 18/20 (A), scanability 23/25 (A), label economy 18/20 (A),
consistency 14/15 (A), detail placement 18/20 (A). The QA-only explanatory copy is intentionally explicit. This is not an
all-content or all-export grade. Motion, audio, document-export fidelity and missing A2MDX interaction contracts remain
separate open work. Generic A2MDX Button was still inert at this checkpoint; the later local copy action supplies one explicit supported
contract. Arbitrary tool invocation remains unsupported. No commit, push, merge or deployment.

### Motion Canvas: live fidelity and fullscreen aspect-ratio repair

Fresh `art_c4a94e14b5af` was created from an exact 3-frame, 9-second synthetic motion document (frame durations 2, 3,
and 4 seconds). The saved object matches every supplied field and HTML byte. Live inspection exposed a fullscreen
layout defect: the 16:9 iframe measured 810x669px (ratio 1.21076) in an 838px viewport. The player forced full height
while separately capping width, distorting the declared stage.

`MotionCanvasPlayer.vue` now owns one aspect-ratio variable per supported ratio and sizes its fullscreen iframe to the
smaller of available stage width and ratio-adjusted stage height. A size container supplies the actual content area;
viewport-height guesses and repeated ratio-specific fullscreen selectors are removed. Inline sizing is retained.
This is the player's irreducible stage geometry; no generic controls or design-system chrome are rebuilt.

After the fix, the live agent created three new instances in `conv_f38733f00d66`, each exactly once with exact supplied
content: Wide `art_84dfce425f9e` (16:9), Square `art_95541c1197e0` (1:1), and Portrait `art_2bddca613f98` (9:16).
At desktop/phone widths 838/390px, measured stage dimensions are respectively 810x455.625 / 362x203.625 (wide),
705x705 / 362x362 (square), and 396.5625x705 / 362x643.5547 (portrait). Every iframe fits within its stage; measured
ratios match the declared ratios within 0.002. Screenshots retain both widths for all three. The source CSS remains
unchanged by the player. The new supplied fixture corrects its own footer contrast on the light frame; that is an
authored document change, not a renderer repair.

Live controls: End selects the final frame at 9s, Home returns to the beginning, 30 ArrowRight steps select frame two
at 3s, playback reaches the final frame and stops, Restart begins frame one, and Pause stops the playback state.
The header download produced `motion-qa-wide.html`. Removing only the expected CSP and exact app-owned runtime script
recovers the authored source byte-for-byte. The downloaded document was served independently and played from the first
to the final frame. Export fit at arbitrary viewport ratios was unverified at this checkpoint; the later standalone export increment
below supplies that evidence. Independent playback alone is not that proof. The saved content remains script-free; only the owned runtime executes in the sandbox/export.

The multi-create response exposed a separate fidelity issue: the agent's handwritten Wide/Square labels are swapped
around two correct artifact references. Saved content and each native artifact header are correct. This is not counted
as a passing reference-to-label presentation check. Stored tool request/title/result pairs are correct by call ID (`motion-reference-association-diagnostic.json`); the final
text has the swapped references. The model-message boundary remains to be traced before selecting a fix.
The app also briefly returned to its loading state; saved instances were verified before recovery, with no creation retry.

Verification: 19 existing motion/sandbox frontend tests pass, scoped ESLint and UI governance pass, and the type-baseline
gate passes (1,189 known errors; one existing error fewer). Existing unit tests stub iframe layout; no cosmetic CSS/class
assertion was added as purported layout coverage. The real browser's pre-fix wrong-ratio measurement and post-fix six
exact geometry checks provide the relevant regression evidence. The production build passed (session 78839 exited 0; 2m2s),
`motion-ratio-build.log`, with existing chunk-size warnings. No new UI guidance is needed:
this enforces the existing declared aspect-ratio contract. No commit or deployment.

Evidence in the local QA directory: `motion-canvas-fidelity-proof.json`, `motion-canvas-ratios-persistence.json`,
`motion-canvas-ratios-content.json`, `motion-ratio-browser-proof.json`, `motion-canvas-ratio-before.png`,
`motion-ratio-{wide,square,portrait}-{838,390}.png`, and `motion-export-proof.json`.
Bounded player information clarity: 90/100 (A): action clarity 18/20 (A), scanability 23/25 (A), label economy 18/20 (A),
consistency 14/15 (A), detail placement 17/20 (B+). This grades the player, not the erroneous generated label mapping.

### Artifact creation confirmations carry their authoritative preview

The recorded motion tool request/result pairs and a replay of those pairs through the real Responses adapter preserve
all three call IDs and saved IDs (`motion-reference-adapter-replay-proof.json`). The generated final text still swapped
Wide/Square labels. This does not establish a transport-order bug. The original provider request itself was not captured.

The creation tool now includes the already-computed snapshot preview in its final saved confirmation, when present.
This gives the model the canonical title beside that call's saved ID, instead of requiring reconstruction from the
parallel inputs. The first delta and final confirmation share that same preview; no second summarizer invocation,
additional database query, new title inference, alias, migration or frontend wire parser is introduced. The tool's
teaching description says to pair each ID with its own preview rather than completion order. Types without a registered
preview do not gain an invented title. This improves the result contract; it cannot guarantee correct free-form labels
from every model. Existing persisted responses remain readable.

The existing creation regression was strengthened to require the exact saved preview/title in the final confirmation.
It fails against the previous producer, then the 184 selected creation/preview/tool-executor tests pass. Scoped Ruff and
format checks pass; Pyright for the producer has zero errors/warnings. Narrow verification is appropriate for this
additive result metadata change; no DB, migration, dependency or execution-lifecycle mechanism changed.

The owned isolated backend was restarted on port 8002 with normal authentication and documented local service settings.
Live creation in `conv_f38733f00d66` saves exactly three supplied report objects, once each: Alpine `art_4566831be31d`
(0%), Coastal `art_cbe1b36d7eb9` (68%), Urban `art_b2f2aa55ed68` (100%). Each stored tool confirmation contains the
correct preview/title paired with its saved ID, and the generated response has all three matching labels/references.
Opening each card shows the matching report title/value and preserves Unicode. At 390px, the report panel has client
and scroll width 368px. Evidence: `artifact-identity-preview-live-proof.json`, `artifact-identity-preview-coastal.png`,
`artifact-identity-preview-urban.png`, `artifact-identity-preview-mobile.png`, and the before/after test logs.

The first post-restart request disappeared before reaching the backend or persisting a user turn; the DB had no new
reports before the reconnect/retry. The successful retry is the evidence above. The transient client loading/reset
behavior remains open. The report card preview also exposes Markdown markers in its subtitle; that visible polish
issue remains separate work. No new UI pattern or guidance was introduced by this producer result change.
No commit, push, merge or deployment; the broader artifact goal remains active.

### Report card excerpts render Markdown as readable text

The live report cards exposed raw `#`, `**`, link syntax and code delimiters because the report summarizer sliced the
source Markdown. Report previews now reuse the existing CommonMark document renderer and extract plain text before
applying the existing 80/200-character excerpt limits. Inline punctuation is retained, image alt text remains readable,
and chart JSON plus hidden script/style content are excluded. Code text, escaped literal asterisks, numbers and Unicode
are preserved. Word-aware truncation marks omitted text with an ellipsis instead of silently cutting a word or Japanese
text. The stored title/body and the full document renderer are unchanged. No browser-side source rewriting or second
Markdown grammar was added.

Both regression tests fail before their corresponding fixes: the first catches raw source/link-URL truncation in the
preview; the second catches omitted text without an ellipsis. Final verification passes 120 selected preview, creation,
DOCX and PDF tests, Ruff/format/diff checks and Pyright (zero errors/warnings for the two producer/helper files).
The shared text conversion parses the complete document so link syntax and definitions are interpreted before excerpt
selection. That adds linear CPU work, not I/O: a local synthetic probe measured 0.54ms/73 bytes, 10.38ms/7,300 bytes and
100.42ms/73,000 bytes. These are bounded observations on this host, not a general latency guarantee. No new cache,
database query, remote request or persistence field was introduced.

After a normal local-backend restart, the existing Alpine/Coastal/Urban cards show readable previews without a data
migration. Fresh report `art_7172d9e817a6` in `conv_f38733f00d66` saves the supplied Markdown exactly, including its link,
inline code, escaped literal asterisks and Unicode. Its final confirmation preview contains readable 0% text and an
ellipsis in the shorter excerpt; the longer excerpt includes the full 東京 text. Opening the report preserves the working
link and code formatting, and renders the literal `*literal*` unchanged. All four earlier QA reports remain byte-for-byte
unchanged. At 390px the report panel's client/scroll width is 368px. A prior fresh instance exercised the first plain-text
change; the final fresh instance above verifies the word-aware truncation too.

Evidence: `report-preview-before.log`, `report-preview-truncation-before.log`, `report-preview-final-tests.log`,
`report-preview-final-types.log`, `report-preview-live-proof.json`, `report-preview-final-fixture.json`,
`report-preview-final-desktop.png`, `report-preview-final-mobile.png` and `report-preview-parse-timing.json` in the
local QA directory. Backend is port 8002, PID 32974, session 99311, log `backend-report-preview-final.log`.

Bounded report-card information clarity: 91/100 (A): primary clarity 19/20 (A+), scanability 23/25 (A), label economy
17/20 (B+), consistency 14/15 (A), detail placement 18/20 (A). The full body stays behind the existing report interaction;
intentional literal punctuation is not mistaken for formatting to remove. No new UI guidance is needed: this repairs
the existing preview contract. This backend-only presentation change needs no new SPA build; the prior motion build
already passed. No commit or deployment. The broader artifact goal, including interaction/component expansion and the
remaining export/lifecycle checks, remains active.


## Guided Steps: native navigation and retained local state

`Steps` and `Step` extend the strict basic catalog to 36 names. They reuse the private tab renderer, native
`STabs` and `SButton`; there is no new dependency, authored JavaScript, persistence schema or action endpoint.
`Steps` requires an accessible label and nonempty direct `Step` children with nonblank titles. An optional initial
id must identify a direct child. Steps cannot be nested in Tabs, Steps or Form; Tabs cannot be nested in Steps.
A form inside an individual Step retains its explicit submission contract. Local Next does not submit or mark a
step complete. Numbered labels, first/last bounds, step status and panel focus make navigation observable.

Normal Settings authoring produced draft `art_e7c51f20e56f` in `conv_dda25e27fba7`. The preview's filtered account
list survived Next and Back. Save created catalog `9357263e-9725-41a8-acfa-c54cd050843e` with the exact authored
source/example and one active MainAgent assignment. Fresh runtime conversation `conv_d5422fa918a7` created exactly
one instance, `art_629d5e85fbc4`; the persisted JSON exactly matched the supplied runtime fixture, including array
order, line breaks, Unicode and 0/0.37/1 values.

The saved runtime rendered all three records as 0%, 37% and 100%. Searching Café showed one row. Next focused the
Review tabpanel with 37%; the last step showed Needs sign-off and disabled Next. Returning retained Café. Native
Home/End/ArrowRight navigation selected the expected steps. At a 390px viewport the artifact was 325px wide with
323px client and scroll widths; the document stayed 390px wide. All steps remained reachable with Back/Next and
the horizontally scrollable native tabs. Desktop and phone screenshots are in the local QA evidence directory.

Verification: 141 backend renderer/service checks and 36 frontend parser/Tabs/Steps/Filter checks pass. Removing
the Step parent restriction made the orphan-Step regression fail; turning off step rendering made the workflow
regression fail. Both mutations were restored and the affected suites passed. Ruff/format, scoped ESLint/Prettier,
backend Pyright (zero errors/warnings), frontend policy/UI governance and the existing frontend type baseline pass.
The production build passed with existing font/chunk warnings. No additional shared UI guidance is needed: this
composes established controls. Bounded design review: hierarchy, spacing, readability, native consistency and
interaction each meet the existing control standard; this is not a claim of complete workflow-product coverage.

The final live revision also passed. With Café filtered and Review selected, the agent read and updated the same
`art_629d5e85fbc4`, changing only top-level readiness from 0.37 to 0.42. The open panel updated to 42% without a
reload, Review stayed selected, and Back restored the Café filter and its unchanged 37% row. A read-only comparison
against the isolated local database proved the complete JSON differed only at that one field and the conversation
still contained exactly one instance. Evidence: `steps-revision-proof.json`, `steps-revision-review.png` and
`steps-revision-filter.png` in the local QA directory.

Provider availability initially delayed this check: `/api/v1/models` returned 503, then exposed an unverified
provider result and correctly disabled Send. A read-only check of the configured OpenAI key and the product's own
credential-resolution/inventory path both succeeded. Normal app reload then verified the provider and enabled
sending. No provider setting, auth, billing or guard was changed. The exact cause of the transient catalog failure
remains unproven. The intermittent startup/settings timeout recovered using Retry and reload; its cause also
remains open. The broader artifact-quality goal remains active. No commit, push, hosted CI, merge or deployment is
claimed.


### Motion Canvas: standalone export preserves the authored viewport

The downloaded wide fixture reproduced a separate export defect at a 390×844 browser size: its authored motion root
filled 390×844 (ratio 0.4621) despite the artifact declaring 16:9. The app player had already been corrected, but the
standalone HTML download did not carry the artifact's declared geometry.

The motion export builder now packages the unchanged sandboxed HTML/runtime inside an opaque script-only iframe.
The trusted outer document fits that viewport to the declared 16:9, 1:1 or 9:16 ratio and centers it with black
letterboxing. A separate viewport preserves authored vw/vh calculations as well as the frame dimensions. The outer
load handler starts the existing control protocol, retaining standalone autoplay without changing the authored HTML
or duplicating the playback runtime. The shared blob/anchor download operation is extracted and reused; ordinary
HTML exports retain their existing sandbox builder and behavior. No API, stored data, provider, migration or new
dependency is involved. Existing downloaded files need to be downloaded again to receive this packaging.

Normal live agent creation in `conv_d5422fa918a7` produced exactly three fresh instances with exact supplied content:
Wide `art_f6ca96fb02ef`, Square `art_6551deb5c800`, and Portrait `art_6dacab0de7a0`. Each native download button
produced an actual HTML file. Decoding each file's inner document recovered exactly the original sandboxed document
and owned runtime from the earlier successful export, byte for byte. Sandboxing retains only allow-scripts; no
same-origin, form, popup, top-navigation or network capability is introduced to the authored content.

The actual downloaded files were served independently for browser inspection. At 390×844 the exported frame sizes
are 390×219.375, 390×390 and 390×693.328px. At 1280×720 they are 1280×720, 720×720 and 405×720px. All six frames
fit their windows and match their declared ratios within browser pixel rounding; document width never exceeds the
viewport. Screenshots show readable Unicode, centered layouts and retained footer placement. First-to-final-frame
autoplay and the absence of console errors were checked live. This is desktop Chromium evidence, not an all-browser
compatibility claim or a native video export.

The existing download regression is strengthened instead of adding another state-only test. It failed before the
fix because the exported document had no isolated viewport. It now checks the downloaded blob, declared ratio,
sandbox, exact Unicode source, CSP, timing runtime and retained downloaded-state notification. The restored motion,
HTML and sandbox suite passes 30 checks. ESLint, formatting, test policy (1,064 files), UI governance and diff hygiene
pass. The type gate passes against its existing 1,189-error baseline (one existing error fewer), and the production
build passes in 4m30s with the existing chunk-size warning. Both processes exited 0.

No shared UI guidance update is needed: this corrects export fidelity for an existing declared aspect-ratio contract.
Release-note summary: Motion Canvas downloads now retain their wide, square or portrait layout when resized,
including on narrow screens, while preserving source content and autoplay. Previously downloaded files are unchanged.
The broader artifact-quality goal remains active; no commit, push, hosted CI, merge or deployment is claimed.

Evidence: `motion-export-fit-before.log`, `motion-export-fit-final-tests.log`, `motion-export-fit-persistence.json`,
`motion-export-fit-downloads.json`, `motion-export-fit-geometry.json` and six `motion-export-fit-*-390/1280.png` captures
in the local QA directory.


### Button: explicit local copy action

A2MDX `Button action="copy"` now copies the exact string supplied through `value`, with a required nonempty label.
The action name and supported variant are literal contracts; unsupported actions, unknown attributes, a value without
copy, non-string values, and hidden child content are rejected before saving. Empty string values are valid. Ordinary
buttons without an action retain their disabled display-only behavior. This expands an existing component, leaving
36 component names in the basic catalog.

The private copy control composes `SButton` with type=button, native keyboard activation, loading state and concise
status feedback. It copies the validated raw string rather than rendered Markdown text, preserves spaces, tabs, LF
and Unicode, and handles browser clipboard rejection locally. Rebinding clears old feedback; an asynchronous result
for a superseded value cannot mark the current value copied. Copy does not submit an enclosing Form, invoke an
agent/tool, make a request or change saved content. The old ghost-to-tertiary translation was removed from the authored
button paths because the actual shared button API already supports ghost. No new dependency, action endpoint,
persistence field or migration was added.

Normal Settings authoring created `art_93324869f96c` in `conv_73036da8f741`. The initial QA fixture incorrectly named
its multiline input type `multiline`; the authoring agent used the canonical `textarea`. This correction is recorded
explicitly in `copy-button-draft-proof.json`; all other source and sample fields matched. Save produced catalog
`52ba859e-ff82-4491-9604-2dc48f31fc2e`. Preview Enter copied the example string exactly, including its two leading
spaces, blank line, final LF and Unicode. Its form remained preview-only.

Runtime `conv_d5422fa918a7` created exactly one instance `art_1c0eeed89f53`, with every supplied runtime field exact.
Enter and Space copied its exact source text on desktop and at 390px. An unsent local note remained intact; no form
submission occurred. The artifact measured 325px, with client/scroll widths both 323px, and the page stayed 390px wide.
A persisted same-artifact revision refreshed the copy binding, cleared stale success feedback, and copied the revised
string exactly. Stored content matched the complete revised fixture, no duplicate instance existed and state remained
only stream_status=complete. The QA note was explicitly cleared before revision, exercising the clean-form rebind;
existing dirty Form snapshots retain their own established revision contract.

The first natural-language revision exposed a distinct composer defect: an intended blank line was absent from the
stored user request and then from the model's update input. A DOM probe retained the blank-line block structure;
ChatInput.vue's serializeInputNode/getPlainTextContent joins leading inline text with following blocks without the
required boundary. This was not a clipboard or artifact serializer loss. A follow-up using explicit JSON escapes
produced the exact intended revision. The composer defect was open at this checkpoint; the following increment repairs and verifies it. A transient
first runtime send also failed before any user part, artifact or active run existed; a read-only check preceded its
single retry. Startup/provider intermittency remains separately unresolved.

Verification: 150 backend renderer/service checks and 39 frontend copy/form/parser/Steps checks pass. New boundary
checks failed before implementation. Temporarily accepting numeric clipboard values and trimming copied strings each
failed their authoritative regression; both mutations were restored. Clipboard denial and retry are exercised at the
mocked browser boundary, not claimed as live permission-policy tests. Ruff/format and focused backend Pyright pass
with zero errors/warnings. Scoped ESLint/formatting, test policy (1,065 files), UI governance, the existing type baseline
(1,189 known errors; one fewer) and the final production build (2m14s) pass. Existing KaTeX test-environment and build
chunk warnings remain. No full hosted-CI or all-browser claim is made.

No shared UI guidance update is needed: this uses the existing button/status pattern; the new authoring contract is
in the grammar and artifact teaching prompt. Release-note summary: artifact authors can add a working Copy action
that preserves supplied text, reports clipboard outcomes, and stays independent of form submission. Long-label stress
against the shared button's intrinsic sizing was pending here and is resolved in the later long-label increment. The broader goal remains active;
no commit, push, merge or deployment.

Evidence in the local QA directory: `copy-button-*-proof.json`, `copy-button-backend-mutation.log`,
`copy-button-spa-mutation.log`, `copy-button-runtime-desktop.png`, `copy-button-runtime-phone.png`,
`copy-button-runtime-revised.png`, and `composer-linebreak-probe.json`.


### Composer-to-artifact source fidelity

Live revision QA exposed line loss before the model received the request. ChatInput's old serializer appended block
suffixes but omitted the boundary between leading inline text and a following browser-created DIV. It also counted
an empty block's placeholder BR as content. The paste handler independently trimmed edges, collapsed three or more
LF characters, and removed zero-width characters, including the joiner in emoji. Submission preparation, transport
and the shared backend BaseAgentRequest validator each trimmed substantive message edges again.

The composer now handles block boundaries and empty-line placeholders while removing only a delimiter it added for
the final block. It preserves authored text and still excludes autocomplete suggestions and serializes mention badges
through the existing identity contract. Plain-text paste retains spaces, tabs, blank lines and Unicode, converting
CRLF/CR to the browser's LF convention only. Native insertion and its undo history remain in use. Substantive text
stays exact through prepared submissions, API payloads, retry context and backend validation. Whitespace-only messages
still use the existing empty-body/context-only contract; non-string and empty-without-context rejection is unchanged.
No schema field, endpoint, permission, database structure or dependency changed, and no history was rewritten.

The regression suite first failed at each owning boundary: eight composer/paste cases, two preparation/transport
cases, and the API source-preservation case. The restored frontend selection passes 386 checks across ChatInput,
ChatInterface and useChatApiAndStream; mention/autocomplete, attachment-only, retry and cancellation coverage remains
active. A temporary removal of the new block prefix made its regression fail, then the restored composer suite passed
97 checks. The API selection passes 68 checks, including all six new message-contract cases and existing prompt,
context, conversation and model-validation regressions. Scoped Ruff/format/ESLint, test policy and UI governance pass.
Frontend typing passes its 1,189-error baseline with one fewer existing error; production build passes in 2m1s with
existing chunk warnings. Focused backend Pyright reports zero errors and eight warnings outside the changed validator.
These focused checks are appropriate for DOM/string transformations and one request validator; no DB, auth, migration,
worker or stream-lifecycle mechanism changed. The unrelated earlier serial MCP gate failures remain separate.

Native browser paste reproduced the actual DIV/BR structure rather than bypassing the paste handler. Cmd+Z restored
an empty editor; Cmd+Shift+Z restored the full source. The first live run proved the interior summary exact but exposed
the final backend edge trim; that evidence is retained separately. After loading the corrected backend, the complete
new request `msg_1792183069711_8fcd25nyi` matched its complete source fixture exactly, including two leading spaces,
the final LF, three consecutive LF characters and the joined emoji. The model then created exactly one new instance
`art_3f9f8ce7e143` with the full expected content. Existing `art_1c0eeed89f53` remained unchanged. Enter and phone-width
copying recovered the exact original summary, completing the native paste → stored request → created artifact →
clipboard path. At 390px, artifact client/scroll widths were both 323px and the page stayed 390px wide. Rendered text,
Unicode, form controls and copy feedback were inspected in desktop and phone captures.

The previous QA tab had moved to Topics settings and was left untouched; a separate QA tab performed this check.
The local backend uses normal authentication and the existing isolated database/cache/storage. Both backend and SPA
must contain this change for full edge preservation; deploy backend before or with SPA. Older clients may still trim
before sending, and older backends still trim incoming edges. No deployment was performed. No new shared UI guidance
is needed because controls and layout are unchanged. Release-note summary: chat preserves substantive source whitespace
and joined emoji when authoring artifacts, including native paste and undo/redo. Long authored-button labels are
verified in the following increment. The broader artifact-family backlog remains; the goal is active, with no commit,
push, merge or deployment.

Evidence: `composer-fidelity-before.log`, `submission-fidelity-before.log`, `composer-api-before.log`,
`composer-fidelity-full-tests.log`, `composer-api-tests.log`, `composer-fidelity-mutation.log`,
`composer-fidelity-native-dom.json`, `composer-fidelity-redo-dom.json`, `composer-fidelity-interior-proof.json`,
`composer-fidelity-request-proof.json`, `composer-fidelity-artifact-proof.json`, and desktop/phone captures in the local
QA directory.

### Long authored-button labels

The fresh copy-review artifact exposed a real phone layout defect: the shared button's intrinsic minimum width kept
a long label at 636.375px inside a 325px artifact pane. The control extended beyond the 390px viewport and clipped.
The repair belongs to `SButton`: an opt-in `wrapText` prop lets its root shrink within the available width and wraps
long words while retaining the complete label. Both actionable copy buttons and display-only A2MDX buttons enable
it. Existing header buttons retain their default one-line behavior. There is no feature-specific CSS override,
truncation, new A2MDX attribute, backend change, permission change or dependency.

Live `art_21f628762f65` now renders its complete natural-language label in a 259px by 74px button on the phone.
A second fresh artifact, `art_f5e3efdbae63`, tests a long unbroken reference plus French and Japanese text. Each
request created exactly one instance, and the complete persisted content matches its fixture. At 390px the second
button is 259px wide, with label client/scroll widths both 241px; at 1280px it is 541.5px wide, with label client/scroll
widths both 524px. The full page stays within each viewport. Phone Enter and desktop Space copy the exact source,
including its whitespace and joined emoji. Tab reaches Send Note and scrolls it fully into view without submitting
the form. Desktop and phone captures were visually inspected. The synthetic long token necessarily spans multiple
lines; the UI preserves its complete content rather than hiding it.

The existing copy regression now asserts a bound full label and its revision, alongside exact clipboard/form behavior.
A temporary 24-character truncation failed this test; the source was restored and all 48 shared-button, copy, form,
parser and Steps tests pass. Browser dimensions own the geometry proof; the DOM test environment is not treated as
a layout engine. Scoped ESLint/Prettier, frontend test-quality policy, all 1,065 test-file policy checks, UI governance
(144 changed source files / 50 product Vue files), the existing 1,189-error type baseline (one fewer) and production
build (1m19s) pass. Existing chunk warnings remain. Earlier unrelated MCP fixture failures remain unresolved; these
checks do not establish a fully green repository or hosted CI.

No shared design-guidance change is needed: this implements the existing native-component reuse rule at the owning
primitive. Release-note summary: long authored action labels stay readable and usable within narrow artifact panels.
The scoped information-clarity review is 92/100 (A): primary action 18/20, scanability 23/25, copy economy 17/20,
non-duplication 15/15, progressive disclosure 19/20. This score covers only the tested button/form surface, not the
whole artifact system. The broader goal remains active; no commit, push, merge or deployment.

Evidence in the local QA directory: `long-button-before.{json,png}`, `long-button-after.{json,png}`,
`long-button-unbroken-{phone,desktop}.{json,png}`, `long-button-persistence-proof.json`,
`long-button-mutation.log`, `long-button-final-tests.log`, and `long-button-{lint,format,policy,tests-policy,ui,typecheck,build}.log`.

### Magazine: shared viewer controls, modal focus and live lifecycle

Magazine is a separate self-contained HTML artifact, not a native A2MDX component. The live viewer exposed a keyboard
defect: reverse-Tab from Close through Download reached the chat's Send Note button behind the modal. Its bespoke
toolbar also duplicated button/icon styling. `MagazineTag.vue` now composes the existing fullscreen `SDialogBase`
and `SButton` primitives. The shared dialog owns modal focus and background exclusion; the renderer owns the preview,
HTML frame, Download and Close actions. Opening focuses Close, Escape from the host controls dismisses only this
viewer, and closing restores focus to its opener. The opener stays visible instead of relying on hover. Custom SVGs,
button styles and the bespoke fullscreen shell were removed (137 net lines removed across implementation/test).
Existing iframe sandbox and export policies are unchanged. There is no dependency, backend, permission or migration
change. Keyboard events inside a cross-origin sandbox do not bubble into the host; Tab out to the toolbar before
using host Escape. A browser can briefly move focus to its own chrome while leaving an iframe; returning with Tab
reaches the toolbar, and background app controls are excluded while the dialog is open.

The first live request unnecessarily asked for confirmation instead of emitting the already-requested magazine.
An explicit continuation produced `art_9d643f605ccd`; this is recorded as authoring friction, not clean first-attempt
creation. Its complete HTML exactly matches the supplied fixture, including Unicode, responsive cards, all three
percentages, SVG accessible text and native disclosure. After the repair, a fresh explicit magazine emission created
exactly one new instance, `art_c390dc786cb5`, with the complete new fixture and 72% value. Desktop and 390px phone
renders were inspected. Phone content and page client/scroll widths stay 390px; the fullscreen toolbar has aligned
32px shared buttons. Disclosure works with pointer and keyboard. The strengthened focus regression first failed on
the original code. A temporary non-modal-root mutation also failed, then the final restored selection passed all
24 magazine/lifecycle/sandbox/shared-button checks. Existing Escape isolation and focus-return coverage remain active.

Both real header HTML downloads match their source byte-for-byte after removing only the expected CSP meta tag.
The fresh downloaded file was opened through the existing local preview server and its text, Unicode, percentages,
SVG and keyboard disclosure were verified. The app session expired during verification; normal Google account
selection and existing development-app consent restored access without reading credentials or browser tokens.
Saved-state inspection prevented duplicate creation during recovery. Repeated development hot updates after deleting
the old stylesheet briefly retained a stale style-module error; reloading the saved chat after final restoration
cleared it. This is recorded separately from production-build behavior.

A further agent revision replaced only the fresh magazine's supplied HTML with its 84% fixture. Exactly two magazine
instances remain in this conversation: the first is unchanged, the second retains its original ID and matches the
complete revised source. Opening the earlier reference displays 84%, and its real Download returns the revised HTML
exactly apart from CSP. Both artifacts have viewed/downloaded lifecycle state. No form, outbound message or external
resource was used. This demonstrates creation, reload, inspection, interaction, download and same-ID revision for
these fixtures; it does not establish arbitrary generated HTML quality, all browsers or scripts/external resources.

Scoped ESLint/Prettier, test policy (1,065 files), frontend test-quality rubric, UI governance, the existing type
baseline (1,189 known errors; one fewer) and production build (1m26s) pass. Existing build chunk warnings and earlier
unrelated MCP gate failures remain. No backend runtime checks were repeated because this changes only frontend
composition and its existing regression. Critical review confirmed shared primitive ownership, a single fullscreen
shell, no feature CSS rebuilding button states, retained source fidelity and no new security/transport contract.
No new design-guidance rule is needed: this applies existing shared-control and chat-artifact ownership guidance.
Release-note summary: magazine viewing uses consistent native controls and keeps keyboard navigation out of the
background chat. The broader artifact-family and A2MDX coverage goal stays active; no commit, push, merge or deployment.

Evidence: `magazine-{viewer,fresh,revised}-fixture.html`, `magazine-focus-{before,after}.json`,
`magazine-{persistence,revision-persistence}-proof.json`, `magazine-{fresh,revised}-export-proof.json`,
`magazine-export-render-proof.json`, desktop/phone/export screenshots, `magazine-modal-{before,mutation}.log`,
`magazine-final-tests.log`, and `magazine-{build,typecheck,gates}.log` in the local QA directory.

### Podcast: live generation blockers repaired; fidelity/polish remains open

The first real `create_podcast_episode` request failed before scripting because its resolver call still passed the
retired `use_case="tool"` keyword. `art_3bba8754a417` remains errored with no script/audio. The tool now calls the
current resolver and requires JSON-schema capability, preserving tenant-policy fallback and long-tool timeout.
The old unrestricted mock accepted the broken call; its existing regression now uses the resolver's real signature
via autospec. It failed on the original implementation. A documentation-source test was deleted because it did not
protect runtime behavior; the existing duration rejection test now requires ToolError and its exact message/identity.

After loading that repair, `art_50f5e0018871` saved ten script segments, then failed at TTS admission before paid speech
dispatch: request pricing supported chat, embedding and rerank but had no certified TTS path. The repair is in the
owning request-reservation boundary, not an adapter bypass. Exact `xai/tts` operations now reserve a conservative
UTF-8-byte bound at the captured input-character price. UTF-8 bytes cover code points, UTF-16 units and grapheme
clusters without assuming the provider's Unicode convention. The reservation rounds upward and retains the immutable
rate receipt. Missing/invalid text, unsupported providers/models, unsupported billable meters and nonpositive prices
remain fail-closed. Actual provider-metered settlement and malformed-response accounting remain unchanged.
Official xAI documentation confirms input-character billing; no new numeric price was introduced:
[TTS pricing](https://docs.x.ai/developers/models/text-to-speech) and
[TTS behavior](https://docs.x.ai/developers/model-capabilities/audio/text-to-speech).

New ASCII, CJK/emoji and combining-character bound checks plus rejection cases failed before the repair. Temporary
schema-capability removal, wrong duration exception, Unicode undercount, wrong text-error type and unknown-provider
admission mutations were detected and restored. Final pricing/reservation, dispatch, immutable snapshot, podcast tool
and endpoint checks pass 115 tests. One RuntimeWarning from an existing dispatch test's unawaited AsyncMock remains;
an import-time remote LiteLLM price-map warning uses its local backup. Scoped Ruff/format and Pyright pass with zero
errors/warnings. No schema, migration, API shape, price catalog or frontend source changed. The calculation adds
linear local work over already-bounded text and captured rates, with no new I/O or concurrency. Existing billing
admission, spending, settlement, cancellation and tenant controls remain in force. No full-CI claim is made.
Read-only inspection of this live episode's eight TTS usage events confirms all eight succeeded and settled; every
captured reservation covers its actual charge. This exercises the new admission path with real provider settlement.

The isolated authenticated backend was reloaded with both fixes (PID 77238 / session 37772, port 8002). The third
explicit request successfully created exactly one complete new episode `art_4aca5ff0d3ba`; prior failures remain for
diagnosis. The saved title and ara/rex voices match the request. Audio attachment
`ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c` contains 947,756 bytes. Native browser playback loaded at readyState 4 and
advanced from 0 to 17.219 seconds before being paused; duration was 59.137958 seconds with no media error. The real
Download link produced the same byte count. Full MP3 decoding succeeds: 24kHz mono, 128kb/s; container duration is
59.21 seconds (including encoder/container padding). Volume detection reports mean -23.9dB and peak -4.6dB. These
are technical decode/playback measurements, not a claim of subjective listening quality or pronunciation accuracy.
Transcript disclosure opens through the keyboard and shows attributed turns plus the AI disclosure.

This check also found unfinished quality work:

- The two-minute target yielded about 59 seconds; it is a target, but this is a large fidelity gap.
- Persisted tool arguments preserved `Café, Québec` and `東京` explicitly, including the request to preserve labels.
  The script generator changed them to `Café Québec`/`Québec` and `Tokyo`. Percentages and named statuses remain, but
  exact source-label fidelity is not achieved. The drift is inside script generation, not the chat request transport.
- At 390 CSS pixels, the inline card is about 203px wide while scrollWidth is 252px. The header forces its description
  into a 21.26px column beside the icon and Download control; the title truncates. Voice rows measure 229/238px and
  overflow the card. The screenshot is a confirmed failure, not acceptable mobile quality.
- Technical model/voice metadata is always visible and partly duplicates the voice selectors. Progressive disclosure
  and a clearer playback/voice-change hierarchy still need a focused design pass.
- Subjective audio quality, voice regeneration/preview, seek behavior, and MP3 attachment reuse still need acceptance.

The observed physical-to-CSS viewport ratio was 0.9; tab-specific physical metrics were adjusted to achieve an observed
390px CSS viewport without changing browser zoom, then cleared. No UI polish repair or completed
podcast-family claim is made here. Release-note summary for this functional increment: podcast generation can resolve
its script model and reserve bounded TTS spend instead of failing before audio creation. The next increment must
repair the proven phone layout and source-label fidelity. The broader goal remains active; no commit, push, merge or
deployment.

Evidence in the local QA directory: `podcast-live-request.txt`, `podcast-model-before.log`,
`podcast-admission-before.log`, `podcast-*-mutation.log`, `podcast-admission-final-tests.log`,
`podcast-admission-pyright.log`, `podcast-attempts-proof.json`, `podcast-call-contract-proof.json`,
`podcast-complete-content.json`, `podcast-playback-proof.json`, `podcast-audio-decode.log`, `podcast-live.mp3`,
`podcast-live-billing-proof.json`, `podcast-desktop.png` and `podcast-phone-before.png`.

### Podcast: phone layout, voice settings and native-player acceptance

The confirmed phone defect was repaired in the renderer's composition. The title keeps its complete text and wraps
beside a shared icon-only Download link; the description occupies its own full-width row. Duration, file size and
hosts remain compact. Duplicate voice summaries and the implementation model name no longer compete with listening.
The shared inline media frame already owns the outer inset, so the renderer no longer adds another inset. Native
playback and AI disclosure stay primary; Voices and Transcript are native disclosures. The player now has its full
episode title as an accessible name. These changes affect display only; all persisted metadata remains intact.

Voice rows reuse `SDropdown` and `SButton`, with appropriate flex/grid constraints and native record casing. A shared
dropdown sizing contradiction also required repair: a full-width trigger retained a content-based minimum. Removing
the new shared correction in isolation reproduced 10.62px / 19.69px overlap with the adjacent preview buttons. With
the correction restored, both triggers leave a 3.99px gap and stay within the card. The fix is in the existing dropdown
style owner, applies to its full-width mode and does not rebuild controls in feature CSS. Menu options still expose
their full friendly labels; choosing the current value through the keyboard leaves the voice unchanged.

Closing Voices stops a playing/in-flight preview through the existing cleanup path. Pending voice changes retain a
visible instruction even with settings closed. A live regeneration exposed a contradictory instruction while already
generating; the pending instruction now hides until that request completes, leaving one clear live status. The existing
render, preview-resource and regeneration tests were strengthened, not duplicated. They cover the named player and
download, closed initial settings, cleanup on closure and pending-versus-generating copy. Wrong player name, forced-open
settings and removed preview cleanup each failed temporary mutations, then were restored. The loading-copy regression
failed before its repair. All 52 podcast/dropdown/button checks pass. Real browser geometry owns layout evidence;
the mocked media boundary owns pause/revoke assertions, and neither is represented as the other.

The existing saved episode was reopened and checked at 390 CSS pixels. Card client/scroll widths are now both 203px,
compared with 203px/252px before. After removing repeated inset, its description uses about 203px rather than 21.26px.
The title is fully readable, and expanded voice controls fit without overlap. Live preview entered its Stop state;
closing/reopening settings restored the Preview state without an inline error. Audible sample quality is not claimed.

A fresh explicit agent request created exactly one complete new instance `art_0e1969b638ac`, with the full title
`Field Notes — Café, Québec & 東京 — Release readiness and evidence review`. Its initial ara/rex audio and description
rendered successfully on phone and desktop; Voices starts closed. At 1280 CSS pixels the final card's client/scroll
widths are both 643px. Phone and desktop captures were visually inspected. The fresh script still rewrites the supplied
regional label and undershoots the duration target; this frontend increment does not claim to repair generation fidelity.

Live voice edits exercised both host controls: B rex→sal, then back to rex, and A ara→eve. Pressing native Play applied
the selected voices through the existing regeneration endpoint, with the loading state captured while actually pending.
Each completion retained the artifact ID and exact script text/speaker assignments, replaced the audio attachment and
resumed native playback. There are still exactly four podcast instances in this QA conversation: the two retained failed
attempts, the original successful episode, and this one fresh episode. The original successful content is unchanged.
The final configuration is eve/rex, with attachment `2b92f7cf-89c3-4884-a771-d5b35cb7fca7` and saved duration 52.777s.
Its real icon-only Download returned 845,996 bytes, matching metadata, and full MP3 decode succeeded. Viewed/downloaded
state is persisted. Seeking through the focused native audio scrubber changed currentTime from 1.07395 to 1.601729
while paused. A host-level ArrowRight alone did not establish seeking; the actual native scrubber was then targeted.
No subjective listening, pronunciation or every-browser claim is made.

Final scoped ESLint/Prettier, test-file policy, frontend test-quality rubric, UI governance, the existing type baseline
(1,189 known errors; one fewer) and production build (1m10s) pass. Existing build chunk warnings remain. No backend,
API, permission, billing, dependency or migration changed in this increment, so backend checks were not repeated.
Critical review removed obsolete metadata formatting, kept native/shared ownership, retained data and the established
voice-application behavior, and avoided a parallel media-control abstraction. No new guidance rule is needed: this
applies existing shared-control, one-inset and progressive-disclosure rules. Release-note summary: podcast controls
stay readable on phones, secondary voice settings are tucked away, and previews stop when those settings close.
The broader goal remains active, with exact script labels, duration and missing native A2MDX media support still open.
No commit, push, merge or deployment.

Evidence in the local QA directory: `podcast-layout-before.log`, `podcast-layout-*-mutation.log`,
`podcast-regeneration-copy-before.log`, `podcast-layout-final-tests.log`, `podcast-dropdown-{without,with}-fix.json`,
`podcast-layout-{phone,desktop}-proof.json`, `podcast-layout-created-proof.json`, `podcast-layout-final-proof.json`,
`podcast-regeneration-{playback,copy}-proof.json`, `podcast-layout-seek-proof.json`,
`podcast-layout-final-{phone,desktop}.png`, `podcast-generating-phone.png`, `podcast-layout-final.mp3`,
`podcast-layout-audio-decode.log` and final lint/format/policy/type/build logs.


## 2026-10-16 — Reusable A2MDX Audio component

The active priority is authorable A2MDX components, not further specialized podcast work. The native basic catalog
now has 37 components, including `Audio`. Video remains a component gap and is next.

`<Audio id="recording" label="{{/title}}" file="{{/recording}}" />` binds a nonempty label and an object containing
exactly `file_id`, a canonical attachment UUID. That object must occur in example_data and runtime content; a
source-only @data default would be absent from attachment-reference authorization and is rejected. Audio is a leaf.
No remote URLs, autoplay, custom event handlers, child text or child components are accepted. Supplied transcripts
compose the existing Markdown and Accordion components. No automatic transcription or transcoding is claimed.

The SPA reuses useAuthenticatedBlob, native audio controls, SInlineAlert and SButton. Closing a component while its
download is pending now invalidates the fetch generation, preventing a late object-URL leak. Playback errors use a
local retry action and do not expose raw transport diagnostics. No new dependencies, migrations, or backend I/O were
added. Existing attachment authorization and upload limits remain authoritative. The existing full-blob loading
strategy remains; large-file streaming is not added by this increment.

Live proof: Settings chat authored and saved Recording review (`custom_artifact_9d42799145a744bb92e54d081f649425`),
then the ordinary chat agent created `art_7e2226148c26` in `conv_d5422fa918a7`. Preview and runtime loaded the real
59.137958-second QA MP3. Native play advanced time, pause worked, and the keyboard scrubber sought to 30.142877s.
In-place revisions changed the long Unicode title and swapped to a 52.777958-second existing recording and back,
retaining the same single instance. Both files belong to the owning conversation. Final persisted content equals the
initial content except the requested title, including five actual transcript newlines and zero literal backslash-n
sequences. Desktop 1152 CSS: component client=scroll478. Phone 390 CSS: root client=scroll390 and component
client=scroll259; the full title wraps without horizontal overflow. Viewport overrides are temporary.

Two observations were investigated rather than masked. An older development client initially retained a stale
panel; the backend serializer retained the versioned snapshot, and a freshly loaded current client followed later
revisions automatically without refresh. No product workaround was introduced. The agent also double-escaped an
unchanged transcript on an earlier revision. Exact text was restored through the app, and the artifact reuse prompt
now explicitly distinguishes decoding the read tool's JSON representation from copying JSON escapes into values.
A subsequent ordinary title-only revision preserved the exact transcript. This is a specific live result, not proof
that every future model edit will preserve arbitrary strings.

Validation: 181 backend checks including attachment access boundaries; 58 focused frontend checks and 3 restored
renderer checks; scoped Ruff/format/Pyright and SPA lint/format pass. SPA type-baseline check, 1066-file test policy,
test-quality rubric and UI governance pass. Production build passed in 1m 42s with existing chunk-size warnings.
Three deliberate mutations were caught and restored: attachment-ID validation, late-download disposal and player
accessible naming. Runtime checks were scoped to the component/parser/attachment boundaries; no dependency,
database, migration, or release configuration changed. Hosted CI was not run. No commits or deployment occurred.

Scoped information clarity: 94/100 (A): primary 19/20(A+), scanability 23/25(A), copy 19/20(A+), non-duplication 14/15(A),
progressive disclosure 19/20(A+). No new SPA guidance rule is needed: this follows the existing native media and chat
artifact composition patterns. Ship the SPA renderer before enabling backend Audio authoring in a coordinated
rollout; an older client cannot render the newly authored component. No rollout was performed here.

Evidence: `/private/tmp/artifact-quality-20261014/a2mdx-audio-{saved-type,final-proof,browser-proof}.json`,
`a2mdx-audio-desktop.png`, `a2mdx-audio-phone.png`, and the matching test/build/mutation logs in that directory.

## 2026-10-16 — Reusable A2MDX Video and supplied captions

The basic catalog now contains 38 components. Video is authorable through the same Settings chat, saved type and
ordinary chat creation flow as Audio. It accepts a label, an exact attachment file object and optionally up to eight
supplied WebVTT tracks. Each track has a canonical file_id, language and label, plus an optional strict boolean
default. File IDs and labels are unique; at most one track is the default. Video is a leaf. File references must be
persisted in example_data/runtime content so the existing attachment authorization can resolve them.

Audio and Video share A2mdxMedia, useAuthenticatedBlob, native browser controls, SInlineAlert and SButton. Caption
downloads use the owning artifact's authorization and have independent loading, failure and retry states. Retrying
captions retains the video element and playback position. Supplied transcripts compose Markdown and Accordion.
Normal uploads now accept MP4, WebM, MP3, WAV, OGG, M4A and VTT through the shared picker policy and backend registry.
Binary media ingestion records metadata without decoding binary as text or claiming a generated transcript. VTT
retains its supplied text. Existing limits/authentication apply. No transcoding, remote-media URL support, automatic
transcription, new dependencies or migrations were introduced; media still uses the existing full-blob loader.

Live authoring saved Video review, type custom_artifact_90580c54f1d64462a6db662493f845f5. Ordinary chat created one
instance art_fc8c473c3c8f in conv_d5422fa918a7. Four fixtures were uploaded through the real file chooser: landscape
and portrait nine-second MP4s and English/Japanese WebVTT. In-place portrait and landscape revisions retained the
same single instance and preserved caption objects and transcript exactly. Final content equals the original except
the requested title; its transcript contains four actual newlines and zero literal backslash-n sequences. The native
download matches the original landscape bytes by SHA256.

An actual browser race initially enabled both asynchronously inserted caption tracks. A plain native HTML baseline
reproduced it. Applying authored selection in the following task fixes it; subsequent title-only updates retain the
user's language choice. Live proof confirms English showing and Japanese disabled initially, then Japanese selected
through native controls with exact supplied cues. Space starts playback; the focused native scrubber seeks with the
arrow key. Native fullscreen enter/exit buttons work and preserve the artifact panel. Escape verification is limited:
the browser tool delivers ArrowRight but no Escape keydown to even a plain native fullscreen baseline. An attempted
component Escape workaround did not help live and was removed, including its incidental test.

A blocked caption download produced the shared caption-only warning while video remained available. Clearing the
block and using Retry captions recovered both tracks without changing the paused 4.497414-second position. Network
blocking was removed afterward. Landscape and portrait layouts were checked at desktop and 390 CSS-pixel phone
widths, including long Unicode titles, native controls and transcript access. Final landscape phone root
client=scroll390 and figure client=scroll259. Portrait phone video measures 260.36 by 462.85 with object-fit contain;
normal artifact vertical scrolling reaches the controls/transcript. Temporary viewport overrides were cleared.

Validation: 280 backend and 98 focused frontend checks pass. Scoped Ruff/format and SPA lint/format pass. Focused
Pyright reports zero errors and two existing HTML-parser warnings. Test policy validates 1067 files; frontend test
quality and UI governance pass. Six deliberate mutations were caught and restored: duplicate defaults, binary text
decoding, missing artifact authorization in caption requests, absent caption failure feedback, all tracks selected,
and premature synchronous native-track selection. No temporary diagnostics or Escape workaround remain in product
code. The final production build passes in 1m17s with existing chunk-size warnings. The type-baseline check passes
against 1189 known errors, with one fewer error; the baseline was not updated.

Scoped information clarity: 94/100 (A): primary 19/20, scanability 23/25, copy 19/20, non-duplication 14/15,
progressive disclosure 19/20. This reuses existing native media, shared feedback and artifact composition guidance.
Coordinate the SPA renderer before enabling backend Video authoring; older clients cannot render it. No commit,
push, hosted CI, merge or deployment occurred.

The overall goal remains active. Next: attachment-backed Images, then Document/File components, with shared semantic
asset-reference validation. Current media contracts validate shape and UUIDs but do not prove existence, compatible
media type or conversation ownership before creation; download authorization still enforces access. Validate these
references at the upstream owner with bounded metadata queries rather than adding per-component fetch loops.

Evidence lives in `/private/tmp/artifact-quality-20261014/`: a2mdx-video-{saved-type,final-proof,initial-browser-proof,
playback-proof,keyboard-seek-proof,caption-retry-proof,download-proof,portrait-proof,portrait-layout,phone-metrics}.json,
a2mdx-video-{desktop,phone,portrait-desktop,portrait-phone,caption-failure}.png, and the corresponding final test,
build, typecheck and mutation logs. a2mdx-video-fullscreen-key-boundary.json records the Escape tool limitation;
the earlier fullscreen-final-proof file contains the unsuccessful workaround experiment and is not a passing proof.

## 2026-10-16 — Attachment-backed Image authoring

Image now accepts exactly one source: the existing src string or a file binding to an object containing exactly a
canonical file_id. Uploaded images require string alt text (an empty string is reserved for decorative images).
File references must be persisted in example_data and runtime content, not only source @data. This extends an
existing component; the basic catalog remains at 38. Existing contain/cover and URL-source behavior are preserved.

A2mdxImage owns both source modes, replacing the image-only branches in the generic node renderer. Uploaded images
reuse useAuthenticatedBlob with the owning artifact ID; URL images retain the existing source policy. Both use
SInlineAlert and SButton for failure/retry. The image remains the primary result, without additional panel chrome or
metadata. Default contain preserves the full image within the existing height limit; cover is an explicit crop.
The component adds no dependencies, schema changes, permissions or backend I/O. A displayed attachment makes one
existing authenticated download per source/retry; no server-side metadata lookup loop was introduced.

Live Settings authoring created and saved Image evidence, type custom_artifact_23e1525f9ebd40078482cb19fe8cf4f6,
from draft art_2327eeac4a7b in conv_ab498238c0e6. The preview decoded the actual 1280 by 720 uploaded PNG. The ordinary
chat agent then created one instance art_b75bdb68028a in conv_d5422fa918a7. Both landscape and portrait PNGs were
uploaded through the normal chooser and linked through a sent message. The landscape download exactly matches
all 29,904 original bytes by SHA256. In-place revisions changed the file and long Unicode title while preserving
alt and notes exactly. A clean client followed title and image-file revisions automatically without refresh.

Several observations during development were stale around interrupted reloads and timed-out requests. The initial
upload attempt timed out while the backend restarted, so both files were uploaded again and actual attachment rows
were verified before authoring. An earlier panel snapshot did not follow revisions; durable tool-request snapshots
contained the correct content and updated_at. After reconciling the browser document and verifying the actual
client was ready, a subsequent title revision appeared before the agent finished replying and a subsequent file
revision switched to the portrait dimensions without refresh. No speculative stream/store workaround was added.

Blocking the portrait attachment download produced Image unavailable and Retry; clearing the fault and clicking
Retry decoded the 720 by 1280 PNG. The fault was removed afterward. Desktop and 390-pixel phone views were inspected
with the long title. Phone document clientWidth=scrollWidth=390; the image box is 259 pixels wide with contain and
the existing 320-pixel height cap. The artifact's normal vertical scroll owns content below the fold. Existing URL
image coverage now also exercises Retry directly rather than only recovering through a source revision.

Verification: 201 focused backend tests including attachment-reference/access boundaries; 68 focused frontend tests
covering Image, Audio, Video, parser and composed rendering. Ruff/format, focused Pyright (zero errors/warnings),
SPA lint/format, 1068-file test policy, frontend test-quality rubric and UI governance pass. Production build passes
in 1m10s with existing bundle warnings. Type baseline passes against 1189 known errors with one fewer; the baseline
was not updated. Four deliberate mutations were caught and restored: ambiguous dual sources, removed artifact scope
on the image request, source-only file references and missing image decode failure handling. No mutations remain.
The narrow verification profile matches pure contract/renderer changes; no database, dependency, API route or
migration implementation changed. Hosted CI was not run, and no commit/push/merge/deployment was performed.

Post-change information clarity: 94/100 (A): primary 19/20 (A+), scanability 23/25 (A), copy 19/20 (A+),
non-duplication 14/15 (A), progressive disclosure 19/20 (A+). Host: expanded artifact body and authoring preview;
the host retains panel identity/close/scroll, while the component owns only image loading and recovery. No new UI
guidance is needed: this follows the existing artifact composition, contained image and shared feedback rules.

Next remains shared upstream asset-reference metadata validation (existence, media type and conversation ownership)
followed by native Document/File components. Image/Audio/Video currently validate exact shape and IDs; download
authorization still enforces access. This increment does not claim semantic metadata validation. The goal remains
active. Coordinate client support before enabling new uploaded-image authoring on the backend.

Evidence: `/private/tmp/artifact-quality-20261014/a2mdx-image-{uploads,saved-type,initial-proof,portrait-proof,
download-proof,retry-proof,live-swap-proof,phone-metrics}.json`, image desktop/phone/failure screenshots, and matching
final test/build/typecheck/mutation logs. The final persisted-content proof records the single-instance invariant
and exact unchanged fields.

## 2026-10-16 — Shared attachment validation and agent repair

Complete A2MDX Image/Audio/Video content now validates referenced attachment metadata before persistence, including
Video caption files. Creation, agent replacement, attributed replacement and explicit user edits share this check.
The extractor walks the validated component tree, rather than treating arbitrary file_id-shaped business data as a
media reference. Runtime references must belong to the artifact's chat. Reusable definition examples check tenant
existence and compatible type without requiring ownership by the authoring chat; their preview retains the existing
normal attachment access check. Finalizing a type rechecks its examples in the save transaction, so deleting a file
after drafting cannot leave a newly saved unusable type. Saved finalization retries retain their existing idempotency.

Declared file types: Image JPG/JPEG/PNG/WebP; Audio MP3/WAV/OGG/M4A; Video MP4/WebM; captions VTT. This validates
attachment records and declared formats, not stored byte availability, codec support or decode success. Existing
media loading/retry handles transport and browser decode failures. URL-sourced Image behavior is unchanged.

The shared ownership predicate preserves the download path's existing recovery rule: a current attachment row link
takes precedence; after a reset clears that link, an exact original chat ID retained in metadata can establish the
association. No string coercion is added. In particular, metadata naming the current chat cannot override an actual
row linked to another chat. The download helper and persistence validator now use the same predicate.

The metadata read selects only ID, current chat link, declared file type and the original chat metadata key. It uses
one primary-key IN query for all distinct IDs, with no S3 or per-reference lookup. If B is the pre-existing write-path
query count and U the number of distinct references, the new cost is B + 1 when U > 0, otherwise B. The validated
128-component limit and eight tracks per Video bound reference uses by 128*9; the source/data byte limits also apply.
One and 32 distinct images plus repeated references execute one metadata query; zero references execute none. No
new cache, concurrency, transaction commit, index, migration, dependency or GET-side effect was introduced. Runtime
checks are point-in-time metadata reads; downloads still reauthorize and files can become unavailable later.

create_artifact and update_artifact now convert schema/asset failures to a structured ToolError carrying bounded
field-level feedback. Streamed artifact rejection reuses the same feedback formatter. Invalid content produces no
saved snapshot or success identity. The agent can correct its arguments and retry, while raw validation diagnostics
stay out of its primary reply. This does not claim every model will repair every error without grounded replacement
data; the live tests deliberately supplied the correct existing file ID for the recovery attempt.

Live proof in conv_d5422fa918a7: the agent first attempted Image creation with a real VTT attachment. The server
rejected content.photo.file_id with the allowed image types, then the agent retried with the uploaded PNG. Exactly
one successful new instance, art_4e3416d959c4, was created and rendered. A subsequent edit deliberately used a verified
nonexistent canonical attachment ID. The server rejected it without changing the saved content; the corrected edit
reused that same instance and changed only the requested title. Database event records show failed then completed
tool responses for both creation and editing. No raw validation message occurs in the assistant's persisted text,
and the live chat presents the repaired artifact.

Regression QA also revised existing Audio art_7e2226148c26 and Video art_fc8c473c3c8f under the new validator. Only
their titles changed; exact recording objects, caption arrays and transcript strings were retained. Both loaded
normally: Audio readyState 4/duration 59.137958s; Video readyState 4/duration 9s/1280x720. They remained paused.
The repaired Image decoded at 1280x720 in the live panel. No SPA source or layout changed in this increment, so
frontend build/responsive checks were not repeated; the prior Image/Audio/Video layout proof remains applicable.

Verification: 357 focused unit checks plus 16 post-mutation ownership checks pass. Six real PostgreSQL checks run in
a newly migrated disposable tenant on the separate test cluster: constant metadata query count, every persistence
entry point rejecting missing/foreign/wrong-kind references without writes, orphan provenance parity, save-time
rechecking, successful recovery after restoring the example file and existing finalization rollback/idempotency.
Seven deliberate mutations were caught and restored: disabled chat scope, disabled media-type validation, omitted
save recheck, per-reference metadata queries, omitted create feedback, omitted update feedback and reversed current
row ownership precedence. The positive finalization assertion was added to the existing recovery scenario, not as
a redundant standalone test. Existing unit fixtures now explicitly provide their catalog source field and required
chat context. Ruff/format pass; focused Pyright has zero errors and 19 existing ORM/HTML/action warnings. The focused
profile exercises the changed query against PostgreSQL; no migration, connection-pool or release configuration was
changed. Hosted CI was not run. No commit, push, merge or deployment occurred.

Evidence: `/private/tmp/artifact-quality-20261014/a2mdx-assets-{create-recovery-events,create-proof,
edit-recovery-proof,media-final-proof,audio-proof,video-proof}.json`, a2mdx-assets-final.png and the matching final
unit/PostgreSQL/typecheck/ownership/mutation logs. Backend log: backend-a2mdx-assets.log. The goal remains active;
next are native Document/File components built on these shared attachment contracts.


## Document/File increment — stopping checkpoint (2026-10-16)

The basic catalog now has 40 named components. New Document and File leaves require an explicit nonblank label
and a persisted canonical file reference. Document accepts PDF, DOCX, XLSX, CSV, TXT, MD, JSON and HTML; File accepts
all supported attachment extensions. Existing file-kind and conversation-membership validation applies at every
complete persistence boundary, including reusable examples and save-time rechecking. No migration is required.

The SPA uses shared SSlat/SButton controls and the existing document viewer rather than a second preview engine.
Metadata is fetched only on action; a new metadata-only endpoint reads authorized display fields without S3 parsing.
Preview and download carry artifact access context. Original downloads preserve the server filename and exact bytes.
The shared viewer now sanitizes Word conversion HTML, ignores stale native file loads, and formats the API's ISO
modified timestamps correctly. Its document panel publishes one shared header Download with loading/error feedback;
the previous generic host-owned duplicate was removed. Existing generic catalog loading now requests the presented
artifact type, allowing a mounted chat to refresh a catalog that predates another tab's newly saved type.

Live Settings authoring and save produced Document review, catalog b948508e-e0ab-40e0-8481-18a99cd5b9b6,
custom_artifact_b948508ee0ab40e0848118a99cd5b9b6. Ordinary chat conv_d5422fa918a7 created art_099914a7bbe9.
PDF rendered through PDF.js with page controls; Word retained bold content; quoted CSV retained commas, embedded
newlines and Unicode; Markdown retained headings, lists and tables. CSV original download was 102 bytes and matched
SHA256 80f13eea2b39b9b50b679ff43e7c36eb464d3e3deed9df9179c1bf2206e4cd2f with the exact original Unicode filename.
CSV and Word previews each exposed one header download after the ownership fix. At 390px the page had no horizontal
overflow, all five 259px file rows contained their buttons, and long labels wrapped. Temporary viewport overrides
were cleared. Screenshots and download proof are a2mdx-documents-* in the existing QA directory.

This is an incremental checkpoint, not completion of the broad goal. Additional live checks remain for XLSX,
TXT, JSON and HTML, a persisted in-place revision, and controlled download failure/retry after a clean reload.
The attempted final revision was not persisted during a page refresh and is not counted as passing evidence.
Final ISO-date rendering has a regression test; a completed post-fix live date check is still pending. No new UI
rule is needed: the implementation follows the existing file-row, shared viewer and artifact-header ownership rules.
File-row information clarity: 95/100 A+ (primary action 19/20 A+, scanability 24/25 A+, copy economy 19/20 A+,
nonduplication 14/15 A, progressive disclosure 19/20 A+); this score is limited to the rendered rows, not all artifacts.

Verification before delivery: 252 focused backend unit/API checks and five real PostgreSQL asset checks passed;
focused backend Pyright has zero errors/warnings. The frontend checks exposed a date assertion hidden by old shared
component stubs; rendering the real metadata rows corrected the test and all 37 viewer checks passed. Repository
UI and test policy checks passed. Six executed negative mutations caught omitted artifact access context, unsafe
Word HTML, stale Word conversion, stale file preview, missing newly-required type refresh, and missing download
failure feedback; all were restored. Final broader staged checks and push status are recorded at delivery.


### Delivery checkpoint verification (2026-10-16)

The staged backend snapshot excludes unrelated local MCP work. All 1,521 selected changed-area unit/API/component/
security checks passed (four checks deselected by the fast-test markers), as did eight real PostgreSQL persistence/action/
finalization checks on the separate test cluster. The 52 changed SPA test files passed all 1,396 checks. Backend Ruff
and formatting passed on all 96 staged Python files; focused staged-production Pyright reported zero errors and 136
warnings. SPA source lint, test policy and UI governance passed. SPA TypeScript passed against its existing baseline,
with 1,186 known errors (four fewer across two files). The dependency lock is consistent and Alembic has one head,
0258_funder_enrollment_requests. The final SPA production build passed after running serially to avoid machine memory pressure. Full hosted CI, review, merge, and deployment are separate from this stopping checkpoint.


## Document/File live acceptance completion (2026-10-17)

The remaining Document/File acceptance checks passed in the authenticated local SPA using the complete reviewed
backend stack. The matching SPA source was `a454b75be5a82a65f2b49e3ff7745483e4715e16`, served on localhost:8087;
the backend ran on localhost:8002 against the restored task-only PostgreSQL, Redis and object store. The restored
QA database received the existing migrations through `0260_prompt_block_owner_scope`. Other tasks' listeners and
databases were left alone. No merge or deployment was performed.

The dedicated Settings authoring flow generated and saved Regional file review,
`custom_artifact_84342fa312c5464d8512671b113801b6`, with native Document and File leaves. The already-mounted
ordinary chat discovered that saved type and created `art_618dd9ca8ba1` in `conv_d5422fa918a7`. A later agent edit
changed only its title to “Café, Québec & 東京 — final format acceptance”. The existing Document review
`art_099914a7bbe9` was also edited in place to “Café, Québec & 東京 — document review — final acceptance”.
Both edits survived a clean reload with the same artifact IDs and exact original file objects. Ordinary chat
has no artifact-authoring assignment in this fixture; reusable definition creation was tested through Settings.

PDF, DOCX, quoted CSV and Markdown previews were rechecked. Fresh XLSX, TXT, JSON and HTML fixtures completed
the eight-format preview matrix. XLSX retained percentage formatting and Unicode, and its search filtered to the
supplied Tokyo row. Text retained Unicode and line breaks; Markdown retained headings, lists and tables. JSON
copying returned valid original JSON. HTML is a syntax-highlighted source preview, not an executable page.
All eight original downloads matched their local synthetic fixture bytes; filenames were retained (the browser
appends collision suffixes when the same file is downloaded again).

Live inspection found two preview-source defects: JSON included an internal temporary filename header and HTML
lost its tags through ingestion extraction. The canonical attachment viewer now requests original UTF-8 source through the existing bounded text parser
and streaming temporary-file lifecycle for JSON/HTML, instead of lossy agent-context extraction. The existing
100,000-character preview cap, truncation marker and indicator remain; no additional metadata lookup or per-row
I/O is introduced. Agent-context ingestion is unchanged. Automated review caught a whole-object allocation in
the initial fix; a failing source-preview regression now enforces the temporary-file read path. An additional date defect came from serializing the database's UTC-naive upload timestamps without
an offset. Both attachment metadata serializers now reuse `iso_or_none(..., assume_utc=True)`. New uploads at
00:23 UTC correctly display the previous evening's local date, 10/17/2026, instead of 10/18/2026.

The original file-row download showed “File unavailable” while the restored QA object store lacked the file,
then recovered after the exact fixture was restored. A separate shared viewer-header test temporarily withheld
only the new synthetic JSON object while retaining a backup. The loaded JSON stayed visible, one header Download
remained available, and the viewer showed “Download unavailable / Couldn't download this file. Try again.”.
Restoring the same object and retrying downloaded the exact original and cleared the alert. No fault injection
or viewport override remains active. At an observed 390px viewport, the page width and scroll width were both
390px and every artifact action stayed within the 325px panel. The normal viewport was restored afterward.

Three original-source regression cases and the strengthened UTC-metadata case failed before the fixes and pass
afterward. The focused viewer/ingestion suite passes 44 cases. The combined changed-area sweep passes 1,792
cases; Ruff, repository formatting, dependency-lock verification, one Alembic head and Pyright (zero errors) pass.
Hosted CI is tracked separately on the follow-up PR. This completes the previously listed Document/File live
acceptance gaps; it does not claim exhaustive acceptance of every artifact family or completion of the broader
artifact-quality goal. Evidence is `live-acceptance-*` under the existing task QA directory.
