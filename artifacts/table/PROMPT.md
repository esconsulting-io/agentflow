# Table

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<table>...</table>`, or use `create_artifact(artifact_type="table", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<table>{"rows": [{"name": "A", "count": 3}], "row_key": "name", "columns": [{"key": "name", "label": "Name"}, {"key": "count", "label": "Count"}]}</table>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

Use exactly one input data source: `rows` as an array of objects, or `ref` as the exact `cr_…` cache ID returned by a tool in this conversation. The owner snapshots the complete authorized dataset when saving. Never submit `dataset` or `source`; these are saved by the server. `columns` is the table presentation, not the source dataset descriptors. Rows, series, columns, bands and annotations are JSON arrays/objects, and presentation switches are JSON booleans. Do not use retired x/y, labels/values or data aliases.

Inline rows and bands retain the existing 2,000-row limits. A ref-backed line chart without bands preserves its complete long series and uses the existing density renderer; never truncate rows to fit. Reports retain their own 2,000-row chart contract. For forecast data, preserve declared series roles, bands, partial periods and source notes. Table row keys, formats and annotations follow the shared data-view contract. Use `value_format` for charts; `format` belongs to table columns or metrics.

To change presentation, read the artifact then update with its exact content hash; omit server-owned `dataset`. To change data, supply a new `rows` or `ref`; the owner validates and replaces the snapshot. Existing historical XML formats remain readable but are not new authoring formats.


## Complete authoring contract

Required: one data source. Inline rows also require `columns` (1–20 entries); each row has a unique nonempty string `row_key` (default `id`). Inline tables retain the 2,000-row cap. Ref-backed tables may omit columns/row_key and retain the complete source dataset with pagination. Optional string `title`, string `caption`, `columns` array of objects with required string `key` and `label`, optional `format` exactly `text|number|percent|currency` (default text), optional ISO `currency` only for currency format. Each key must exist in the source. Optional string `row_key` must name unique nonempty row identities. Optional boolean `sortable` and `searchable`. When a ref-backed table omits columns the current table owner derives them from the actual dataset; never invent a synthetic ID. sortable defaults true; searchable defaults true. Numeric-format cells are numbers or null; currency applies only to currency format. No series, aggregate, chart axes or bands.

Use source evidence exactly: preserve units and missing observations, never zero-fill or infer causes. A named-period total uses the dataset whose covered range exactly matches that period. Describe peaks/dips from the source top/bottom evidence; call a pattern recurring only if it actually repeats. Use the returned ref directly rather than copying preview rows or fetching rows merely to prefill a visual. If validation rejects a ref/spec, fix the named field or query the correct source; never silently substitute invented inline data.

Prefer a table for 5+ structured rows; for 1–4 records, bullets may be clearer. Use a separately assigned customer record artifact for editable CRM rows.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
