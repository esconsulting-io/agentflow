# Chart

Create this inline artifact only when it is assigned to your agent. Every native chart is one `chart` artifact whose
required `kind` picks the drawing: `line`, `bar`, `donut`, `scatter`, `bubble`, `heatmap`, `waterfall`, `beeswarm`
or `combo`. Do not emit partial JSON or a raw HTML/Markdown substitute.

Bound to a cached dataset by `ref`, as one self-closing tag (attribute values are strings; JSON arrays go in single
quotes):

```xml
<chart kind="line" ref="cr_0123456789ab" title="Revenue" label_key="period" series='[{"key":"revenue","label":"Revenue"}]' />
```

With inline rows, as one typed JSON object:

```xml
<chart>{"kind": "bar", "rows": [{"category": "A", "count": 3}], "label_key": "category", "series": [{"key": "count", "label": "Count"}]}</chart>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, coordinates or
targets. Only the fields listed for the chosen kind are accepted. Rendering does not perform provider lookups.

## Dataset kinds: line, bar, donut, scatter, bubble, heatmap, waterfall, beeswarm

Use exactly one input data source: `rows` as an array of objects, or `ref` as the exact `cr_…` cache ID returned by a
tool in this conversation. The owner snapshots the complete authorized dataset when saving. Never submit `dataset` or
`source`; these are saved by the server. Rows, series, bands, members and annotations are JSON arrays/objects, and
presentation switches are JSON booleans. Do not use retired x/y, labels/values or data aliases.

Inline rows, bands and members keep the 2,000-row limit. A ref-backed line chart without bands or members preserves
its complete long series and uses the density renderer; never truncate rows to fit. Reports keep their own
2,000-row chart contract. Use `value_format` (exactly `number|percent|currency`, with an ISO 4217 `currency`);
`format` belongs to table columns and metrics. Percent values are fractions (0.25 displays as 25%).

Use source evidence exactly: preserve units and missing observations, never zero-fill or infer causes. A
named-period total uses the dataset whose covered range exactly matches that period. Describe peaks/dips from the
source top/bottom evidence; call a pattern recurring only if it actually repeats. Use the returned ref directly
rather than copying preview rows or fetching rows merely to prefill a chart. If validation rejects a ref/spec, fix
the named field or query the correct source; never silently substitute invented inline data.

To change presentation, read the artifact then update with its exact content hash; omit server-owned `dataset`. To
change data, supply a new `rows` or `ref`; the owner validates and replaces the snapshot.

### line, bar, scatter, bubble

Required: one data source and `series` (1–8 objects with string `key` and `label`). Optional string `title`; string
`label_key` (defaults to `label`); string `group_key`; `value_format`; `currency`.

All series share one value axis. Different units, or series whose maximum magnitudes differ by more than 50×, need
separate charts. Null series values draw gaps; labels, groups and bubble sizes are not nullable. `group_key`
distinguishes repeated labels within up to eight groups, with exactly one series.

- `line`: series may carry `role` exactly `actual` or `forecast`; optional `bands`, `members`, `annotations`.
- `bar`: optional booleans `stacked` (additive series on the same unit) and `horizontal` (suits long labels);
  optional `annotations`.
- `scatter`: `label_key` names numeric x values; optional `x_scale`/`y_scale` exactly `linear|log` (log needs
  strictly positive observations) and string `x_label`/`y_label`. No size, stacking, bands or annotations.
- `bubble`: as `scatter`, plus required `size_key` naming a finite positive numeric column (bubble area is
  proportional to size).

Annotations (line and bar, at most 12): {"type":"event","at":"AXIS_VALUE","label":"Supplied event"},
{"type":"range","from":"START","to":"END","label":"Supplied period"} or
{"type":"target","value":NUMBER,"label":"Supplied target"}. Event/range labels are 1–40 plain-text characters, with
optional string `detail` ≤160 characters. On a category axis, positions name existing `label_key` values; on a date
axis they lie within the data range in the axis's UTC-offset/naive form. `from` precedes `to`. A target lies in the
observed numeric range extended by half its span (or half the equal value, at least 0.5, when all values are equal).
Only supplied events, causes and targets may be annotated.

Bands (line only, 1–3): {"for":"SERIES_KEY","lower":"LOWER_COLUMN","upper":"UPPER_COLUMN","label":"Legend"}, for a
declared forecast series over numeric interval columns. Every row satisfies lower≤forecast≤upper; bounds are null
exactly where the forecast is null, wider intervals contain narrower ones, and the forecast starts at the last actual
point with the same value. Bands keep the 2,000-row cap even when ref-backed. Preserve actual/forecast roles, every
declared interval level, partial periods and the source note (model/holdout error). Query available history through
the available_range end, with at least two full seasons when available unless the user names a narrower window.
Use actual forecast-tool results rather than inventing a trend or bands; show a returned `view_tag` as-is, adjusting
only title and formatting.

Members (line only, 1–2): {"for":"SERIES_KEY","keys":["COLUMN", ...],"label":"Legend toggle"} draws many thin, faint
lines behind one series (for example one curve per row behind their mean), hidden until the viewer turns them on.
`for` names a declared series once; `keys` lists 2–100 distinct numeric columns that are not a series key, the
`label_key`, a band column or in another entry; `label` is 1–40 characters. Values are finite numbers or null.
Members cannot be combined with `group_key`.

### donut

Exactly one `series` object. Optional `title`, `label_key`, `value_format`, `currency`. Labels are unique nonempty
strings; slice values are finite nonnegative numbers with a positive total; null is invalid. No grouping, stacking,
size, bands or annotations.

### heatmap

`series` (1–8 objects; each series labels one grid column). Optional `title`, `label_key`, boolean `show_values`,
`value_format`, `currency`. Labels are unique nonempty strings; cells are finite numbers; null is invalid. No
grouping, size, stacking, bands or annotations.

### waterfall

How a starting value becomes a final value through signed steps: one horizontal bar per row (1–30 rows), drawn top
to bottom in dataset order. No `series`, `group_key`, `bands` or `annotations`.

```xml
<chart kind="waterfall" ref="cr_0123456789ab" label_key="step" value_key="change" baseline="1200" baseline_label="Opening balance" total_label="Closing balance" value_format="currency" currency="USD" title="Balance changes" />
```

- `label_key` (required): step names, nonempty and unique. `value_key` (required): signed finite step sizes; null is
  invalid. `detail_key`: short text beside the step name, string or null, ≤40 characters. The three name different
  columns.
- `baseline` (required): the starting value, a literal finite number. `baseline_label` and `total_label` (required):
  1–40 characters. `baseline_note` and `total_note`: ≤40 characters. Optional `title`, `value_format`, `currency`.
- The final value is `baseline` plus the sum of the steps; it is computed, so there is no `total`. Never invent steps
  to make the total match a figure.

### beeswarm

How one value is distributed across many points per category: one horizontal lane per category (≤20 distinct
values, in order of first appearance), one point per row (≤6,000 rows). No `series`, `group_key`, `bands` or
`annotations`.

```xml
<chart kind="beeswarm" ref="cr_0123456789ab" label_key="region" value_key="order_value" color_key="discount_share" color_low_label="No discount" color_high_label="Full discount" color_label="Discount" x_label="Order value" value_format="currency" currency="USD" title="Order values by region" />
```

- `label_key` (required): lane names, nonempty strings. `value_key` (required): finite numbers; null is invalid.
- `color_key`: a number from 0 to 1, or null, on a low-to-high scale; requires `color_low_label` and
  `color_high_label` (1–20 characters each), which are not allowed without it; optional `color_label` (≤40).
- `detail_key`: hover text, string or null, ≤80 characters. `x_label`: value-axis title, ≤60 characters. Optional
  `title`, `value_format`, `currency`. The keys name different columns. Never invent or drop points.

## combo

Named bar, line and area series on one shared category axis, with authored values instead of `ref`/`rows`:

```xml
<chart>{"kind": "combo", "title": "Revenue and target", "categories": ["Jan", "Feb"], "series": [{"name": "Revenue", "type": "bar", "data": [10, 12]}, {"name": "Target", "type": "line", "data": [11, 11]}]}</chart>
```

Required string `title` (1–120 characters), `categories` (1–100 unique nonempty labels, each ≤120 characters) and
`series` (1–6 objects with unique `name` ≤120 characters, `type` exactly `bar|line|area`, and `data` arrays of finite
numbers or nulls, exactly one value per category). Optional `unit` ≤24 characters and boolean `stacked` (default
false); stacking requires all-bar, complete, nonnegative data. All series share one axis and unit; use separate
charts for incompatible measures. Categories are equally spaced: aggregate irregular observations into regular
periods first. Percentages here are 0–100 values. Maximum payload 64 KiB; prefer 2–4 series.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
