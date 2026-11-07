# Bar chart

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<bar_chart>...</bar_chart>`, or use `create_artifact(artifact_type="bar_chart", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<bar_chart>{"rows": [{"category": "A", "count": 3}], "label_key": "category", "series": [{"key": "count", "label": "Count"}]}</bar_chart>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

Use exactly one input data source: `rows` as an array of objects, or `ref` as the exact `cr_…` cache ID returned by a tool in this conversation. The owner snapshots the complete authorized dataset when saving. Never submit `dataset` or `source`; these are saved by the server. `columns` is the table presentation, not the source dataset descriptors. Rows, series, columns, bands and annotations are JSON arrays/objects, and presentation switches are JSON booleans. Do not use retired x/y, labels/values or data aliases.

Inline rows and bands retain the existing 2,000-row limits. A ref-backed line chart without bands preserves its complete long series and uses the existing density renderer; never truncate rows to fit. Reports retain their own 2,000-row chart contract. For forecast data, preserve declared series roles, bands, partial periods and source notes. Table row keys, formats and annotations follow the shared data-view contract. Use `value_format` for charts; `format` belongs to table columns or metrics.

To change presentation, read the artifact then update with its exact content hash; omit server-owned `dataset`. To change data, supply a new `rows` or `ref`; the owner validates and replaces the snapshot. Existing historical XML formats remain readable but are not new authoring formats.


## Complete authoring contract

Required: one data source and `series` (1–8 objects with exactly string `key` and `label`). Optional string `title`; string `label_key` defaults to `label`; string `group_key`; booleans `stacked` and `horizontal`; `value_format` exactly `number|percent|currency`; ISO `currency`; `annotations` array. Horizontal bars suit long labels. Stacking means additive series on the same unit. An annotation is {"type":"event","at":"AXIS_VALUE","label":"Supplied event"}, {"type":"range","from":"START","to":"END","label":"Supplied period"}, or {"type":"target","value":NUMBER,"label":"Supplied target"}. No other presentation fields.

Use source evidence exactly: preserve units and missing observations, never zero-fill or infer causes. A named-period total uses the dataset whose covered range exactly matches that period. Describe peaks/dips from the source top/bottom evidence; call a pattern recurring only if it actually repeats. Use the returned ref directly rather than copying preview rows or fetching rows merely to prefill a visual. If validation rejects a ref/spec, fix the named field or query the correct source; never silently substitute invented inline data.

All series share one value axis. Different units or series whose maximum magnitudes differ by more than 50× require separate charts. Null series values draw gaps; labels, groups and bubble sizes are not nullable. Group_key distinguishes repeated labels within up to eight groups, with one numeric series.

Chart percent values are fractions (0.25 displays as 25%); currency values keep the source ISO 4217 code.

At most 12 annotations. Event/range labels are 1–40 plain-text characters, with optional string detail ≤160 characters. On a category axis, positions name existing label_key values. On a date axis, positions lie within the data range and use the same UTC-offset/naive form as the axis. Range from precedes to. A target lies in the observed numeric range extended by half its span (or half the equal value, at least 0.5, when all values are equal). Only supplied events, causes and targets may be annotated.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
