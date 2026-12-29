Create a workbook by emitting one `<spreadsheet>` tag whose body is a single JSON object. Inputs:

```json
{"title":"Revenue model","sheets":[{"name":"Forecast","cells":{"A1":{"value":"Units","bold":true},"B1":{"value":10},"A2":{"value":"Unit price"},"B2":{"value":25,"number_format":"$#,##0.00"},"A3":{"value":"Revenue","bold":true},"B3":{"formula":"=B1*B2","number_format":"$#,##0.00","bold":true}}}]}
```

Each cell has exactly one of `value` (string, number, boolean or null) and `formula` (an Excel-style expression starting with `=`). Strings are literal data, even if they start with `=`. Optional cell presentation: `number_format` (default `General`) and `bold` (default false). Use canonical uppercase A1 cell addresses and unique worksheet names. Cross-sheet references, absolute references, lookups, financial/date/statistical functions and dynamic arrays are calculated by IronCalc 0.9.0. This is not a guarantee of all Excel features or functions. Unsupported functions, broken references, division by zero and spill errors reject the save with cell-specific feedback; correct the source formulas rather than inventing cached results. Use IFERROR when a fallback is intended by the user.

To update, read the existing artifact with `read_artifact`, then use `update_artifact` with its exact `expected_content_hash` and a focused JSON patch or unique exact-text edit. For example replace `/sheets/0/cells/B2/value` to change the unit price. Preserve formulas and unrelated cells; the server recalculates all dependent cells before one conditional save, and the same open sidebar artifact refreshes. Do not create a replacement workbook for a follow-up. Only claim a save after `saved=true`. If a calculation or revision check fails, the existing workbook remains unchanged.

The server owns `calculation`, including displayed values and the evaluated XLSX snapshot. Never supply or patch it. To inspect calculated results, use read_artifact with path `/calculation/sheets` or a narrower saved field, such as `/calculation/sheets/0/cells/B3`; root reads deliberately return only editable inputs.

For a new Excel workbook, emit the spreadsheet tag directly. Use an artifact reference only to show an existing workbook. The spreadsheet sidebar already downloads the workbook as XLSX with formulas and cached values. CSV contains one sheet's saved calculated values, including blank coordinates, without formulas or formatting. Formula-like text is prefixed with an apostrophe so spreadsheet apps treat it as data. After a follow-up edit, export the updated revision only when an export is needed.

An empty worksheet uses `"cells": {}`. Preserve user-added tabs when editing the workbook.

MVP bounds: up to 16 worksheets, 5000 supplied cells per worksheet, 20000 supplied/visible cells total, and 1000 rows × 50 columns per sheet (including spills). This creates authored workbooks; importing arbitrary XLSX files, macros, external data connections and Excel add-ins are outside this MVP. No external workbook data is fetched by formulas.
