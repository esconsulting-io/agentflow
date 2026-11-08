# Spreadsheet updates and calculation

## Decision

Use IronCalc 0.9.0 for authored, formula-driven spreadsheet artifacts. The agent uses the existing
`load_artifact_spec`, `create_artifact`, `read_artifact`, and `update_artifact` tools. There is no spreadsheet-specific
editing protocol. Changes target ordinary JSON pointers such as `/sheets/0/cells/B2/value`, guarded by the existing
whole-content revision hash. A successful update publishes the saved snapshot to the same artifact in the sidebar.

This is an authored workbook MVP, not an Excel clone or an arbitrary XLSX editor. It supports multiple sheets,
Excel-style formulas, spilled results, number formats, bold labels, formula inspection, and formula-preserving XLSX
downloads and single-worksheet CSV exports. CSV uses saved calculated values, preserves blank coordinates, and
prefixes formula-like text with an apostrophe using the same protection as query exports. A multi-sheet CSV export
requires an exact `sheet_name`; it never silently selects the first sheet. The agent revises the original artifact
before exporting a new file. Spreadsheet is preselected alongside Report for new agents; existing user assignments
remain authoritative. Imported workbooks, macros, pivots, external connections, add-ins, and arbitrary Excel formatting are
outside this slice. Warehouse query artifacts retain their existing tool-owned contract.

## Research and alternatives

- [openpyxl](https://openpyxl.readthedocs.io/en/stable/simple_formulae.html) reads/writes formulas but does not evaluate
  them. It remains useful for independent export verification, not calculation.
- [LibreOffice](https://www.libreoffice.org/faq/) is free, mature, and offers broad workbook compatibility. Headless
  conversion introduces an office process, profiles, file handoffs, and more operational weight. Keep it as a
  candidate for a future import/compatibility requirement; do not silently switch engines after calculation errors.
- [IronCalc](https://github.com/ironcalc/IronCalc) is a Rust spreadsheet engine with MIT/Apache-2.0 licensing,
  [Python bindings](https://github.com/ironcalc/IronCalc/blob/main/bindings/python/README.md), XLSX export, and modern
  functions. It is explicitly a work in progress. Pin the version, test representative functions, and reject failures;
  do not promise full Excel parity.
- [HyperFormula](https://handsontable.com/docs/hyperformula/guide/license-key.html) has GPL/commercial licensing,
  which complicates adoption in this product. It is not a drop-in permissively licensed choice.
- [SheetJS CE](https://docs.sheetjs.com/docs/csf/features/formulae/) is useful for file interchange; broad formula
  evaluation is not supplied by the community edition. Building our own formula interpreter would be unnecessary,
  high-risk complexity.

### Local engine experiment

The same synthetic workbook was evaluated with IronCalc 0.9.0 and headless LibreOfficeDev 26.8.0.0.alpha0.
LibreOffice consumed IronCalc's correctly namespaced XLSX export. An earlier fixture with unprefixed modern formulas
was invalid for this comparison and its results were discarded.

| Family | Example | IronCalc | LibreOffice |
| --- | --- | --- | --- |
| Arithmetic/aggregation | multiplication, SUM, SUMIFS | Expected result | Expected result |
| References/lookups | cross-sheet, XLOOKUP, INDEX/MATCH | Expected result | Expected result |
| Logic/errors | IFERROR | Expected result | Expected result |
| Dates | DATE/EOMONTH, NETWORKDAYS | Expected result | Expected result |
| Finance/statistics | ROUND/PMT, STDEV.S | Expected result | Expected result |
| Text | TEXTJOIN, TEXTSPLIT | Expected result | Expected result |
| Modern formulas | LET, SEQUENCE, FILTER, SORT | Expected result | Expected result |
| Inline lambda | LAMBDA(x,x*2)(7) | 14 | #VALUE! |
| Invalid input | unknown function, divide-by-zero, missing sheet | Explicit errors | Explicit errors |

There were 18 valid formulas and three invalid formulas. Array anchor values were compared in the engine experiment;
full spilled SEQUENCE cells are separately verified through the production calculation/export path. This is a
representative smoke comparison, not exhaustive function certification. The local LibreOffice build was experimental,
so its LAMBDA result does not establish the behavior of every stable version. One small local run measured 17.7 ms
for native evaluation/export and 1,864 ms for the headless conversion. These are not production latency or throughput
claims.

## Ownership and save behavior

1. Validate explicit workbook inputs: canonical A1 addresses, typed values or formulas, distinct sheet names, bounds.
2. The shared artifact persistence service invokes the artifact's async `content_preparer` before a conditional save.
   Both agent edits and native user content saves use this boundary.
3. The spreadsheet owner evaluates in a separate process. It returns calculated cells and an XLSX snapshot containing
   formulas and cached values. Derived `calculation` fields cannot be authored or patched by the agent.
4. Schema validation and the existing revision-checked write accept the complete candidate atomically. Formula
   errors, stale revisions, cancellation, or resource limits preserve the previous content. No partial worksheet is
   written. Existing shared Updating UI keeps the previous content visible.
5. The sidebar consumes the existing artifact snapshot store; sheet and cell selection survive updates. Downloads
   and the agent's `save_as_file` materializer share the same export helper and return the stored evaluated XLSX.
   Download does not reevaluate volatile formulas.

Root `read_artifact` responses exclude derived data to avoid sending the XLSX base64 to the model. An explicit
pointer such as `/calculation/sheets/1/cells/B1` can inspect saved calculated values through the same bounded reader.

`derived_content_keys` differs deliberately from `server_managed_content_keys`: the latter stays immutable during
ordinary content writes; the former is recalculated by its owner. Registration requires non-streamed content for
these preparations. Derived schema fields must declare defaults so fresh inputs validate before their owner computes
outputs. Preparers receive the preserved immutable inputs but cannot replace their saved values. Existing artifact
types are unchanged. No migration, new database query, background job,
parallel document store, or new agent tool is required.

## Reliability and limits

Two calculation processes may run per API process. Each has a 15-second parent deadline, cancellation cleanup, no
inherited provider/tenant credentials, and bounded input/output. Linux adds CPU and address-space limits. The process
boundary is resource containment, not a complete OS security sandbox. The input is validated cell JSON, never Python,
macros, or arbitrary uploaded binaries. Formula validation uses the existing openpyxl tokenizer to reject external workbook/DDE references and external-content or macro functions, including in inactive conditional branches. Failed candidates never replace the saved workbook or its download. Production network isolation remains an infrastructure responsibility.

MVP bounds: 16 sheets; 1,000 rows and 50 columns per sheet; 5,000 supplied cells per sheet; 20,000 supplied/visible
cells total; 2 MB input, calculated text budget and encoded XLSX limits. Formula ranges can still be expensive;
timeouts reject the candidate rather than blocking the async server indefinitely. Values are finite, strings stay
strings even when beginning with `=`, and formula error feedback identifies affected cells.

Rollback removes the new artifact assignment/type. Existing saved workbooks retain their stored snapshots but require
this renderer and engine version for further edits. Do not migrate them to a different engine silently.

## Acceptance evidence (2026-10-19)

The isolated authenticated app ran on localhost:8087 with the matching local AgentFlow API on port 8002. Synthetic
workbook `art_aca4b6ad79bc` in conversation `conv_c9e8f12dd724` was created and edited by the actual Claude Sonnet 4.6
agent through the normal app. The existing Auth0 and budget boundaries remained enabled.

- Creation: two worksheets, Inputs/Forecast, cross-sheet revenue formula, currency formatting and a spilled SEQUENCE.
- Updates: price 25 → 50 → 75 → 100, calculated revenue 250 → 500 → 750 → 1000. The final update changed the same
  open sidebar without a manual refresh; Forecast and B1 remained selected and the formula source stayed visible.
- Failure: agent attempted `=1/0` once. The tool returned cell-specific rejection; no replacement workbook appeared.
  The saved formula stayed `=Inputs!B1*Inputs!B2`, revenue stayed 1000, and saved timestamp stayed
  `2026-10-19 13:16:44.489578+00:00`. Loading cleared and the previous content remained usable.
- Download: the real header XLSX action succeeded. Independent openpyxl reads confirmed both sheets, cached revenue
  1000, the original formula and currency format, and all three spilled cells.
- Agent export: real `save_as_file` produced a downloadable saved-file artifact. Its downloaded bytes exactly matched
  the header download (SHA-256 `f9ff2dec400b608299d1c63e202de8a63c34500c2cd697c4b8f44948aba67ed7`).
- Reopened attachment: the downloaded XLSX was uploaded through the normal composer. Its existing document preview
  showed both sheets and formula inspection through the same viewer. CSV remains on its existing table path.

The frontend now has one `WorkbookViewer` used by the authored artifact, document viewer and legacy file sidebar.
The existing SheetJS reader preserves worksheets, coordinates, cached formatted values and formulas instead of
flattening XLSX to first-sheet CSV. The artifact adapter projects saved calculation output into the same presentation
contract; it does not calculate in the browser. Shared tabs, pagination, loading/error surfaces and header downloads
are reused. Native cell buttons implement spreadsheet selection/arrow navigation because the general index table's
row sizing, spacing and business-table layout are unsuitable for cell inspection. They are not a new editing system.

Visual review: compact 30px grid rows, fixed readable columns, sticky headers, numeric alignment, restrained selected
cell/header, single formula bar, footer worksheet tabs, one scroll region, and no duplicated artifact title/action
rows. Input data and formulas are read-only in this viewer; edits remain agent-driven. Uploaded XLSX previews preserve
formatted values and formulas, not arbitrary Excel visual fidelity, merged cells, embedded charts or rich styling.

Verification: 14,129 repository blocking unit/component-selector tests passed; 194 focused shared-edit/state/create/
read/calculation tests passed; 65 download/materialization/endpoint tests passed; 52 frontend viewer/document/sidebar
regressions passed. Backend lock/lint/format/type checks and Alembic single-head validation passed; frontend type
baseline, lint, UI governance, test-quality/coverage gates and production build passed. Build required the application's
larger Node heap. Full service-backed CI was not run: its all-shard profile requires a separate disposable database
and Redis configuration; the acceptance database was deliberately not used as a destructive integration-test target.

Negative mutations proved the regression tests fail if the reader drops all but the first worksheet or if persistence
skips owner preparation. Sources were restored and positive focused checks rerun.

No merge or deployment was performed. A pre-existing chat rendering issue exposes empty-message protocol placeholder
text for some provider turns; it is outside the workbook renderer and remains a separate follow-up.
