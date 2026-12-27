# Chart

For a trend use line, for a comparison of totals use bar. Change only `kind` to switch between them.
Use one complete JSON object per chart. Include up to 2,000 rows in each chart unless using a cached dataset.

<chart>{"kind":"line","rows":[{"month":"Jan","units":12},{"month":"Feb","units":18}],"label_key":"month","series":[{"key":"units","label":"Units"}]}</chart>

Use the exact structure above for each simple chart. Keep series as an array. For a simple comparison, separate the label from its numeric measure. For example, “West 17, East 4” means rows [{"region":"West","units":17},{"region":"East","units":4}]. Keep numbers that belong to names or periods such as “Route 66” or “Q2”. Preserve source order unless asked to sort. Keep all series values with their original category and group, including zeros, negatives and missing values.

With cached data, use the exact conversation ref instead of rows. Attribute values are strings, with single quotes around JSON arrays.

<chart kind="line" ref="cr_0123456789ab" title="Revenue" label_key="period" series='[{"key":"revenue","label":"Revenue"}]' />

Use only fields for the chosen kind. Keep labels, dates, units and gaps. Never invent missing values, causes, coordinates or targets.
For edits omit server-owned dataset and source. Replace data only with new rows or ref.
In JSON strings inside XML escape < and > as \u003c and \u003e. Use HTML entities only in XML attributes and ordinary strings in update_artifact.

Use beeswarm to compare distributions of individual observations across categories, such as delivery times by service. Other kinds include scatter, bubble, donut, heatmap, waterfall and combo. Use the full reference for these, formatting, multiple series, grouping, forecasts or annotations.

<!-- agentflow:reference -->

## Dataset charts

Use either rows or ref. A cached line without bands or members can use the full long series.
Optional `title` and `value_format` (number, percent as fractions, or currency with ISO 4217 `currency`).
Use JSON booleans for switches. Use the source's exact period for totals and evidence for peaks, dips and recurring patterns.

### Series

Always use an array of 1–8 objects with `key` and `label`, even for one series. Set `label_key` to the axis column (default label).
Separate incompatible units or series whose maximum magnitudes differ by more than 50×.
For line, bar, scatter and bubble, null values leave gaps. Labels and groups cannot be null.
For repeated categories in these four kinds use `group_key` with one series and up to eight groups.

- line: optional series `role` (actual or forecast), bands, members and annotations.
- bar: optional annotations, `horizontal` for long labels and `stacked` for additive quantities with the same unit.
- scatter: numeric x column in `label_key`. Optional `x_label`, `y_label`, `x_scale`, `y_scale` (linear or log, strictly positive for log).
  Circles are the default. Only for scatter, optionally use `auto_markers: true` to distinguish groups or series by shape. To specify shapes, use `"markers":[{"key":"Commercial","shape":"diamond"}]`. Each key is an exact group value when grouped, otherwise a series key. Overrides take precedence. Shapes: circle, diamond, square, triangle, plus, cross, line, star, sparkle.
- bubble: scatter plus `size_key` for positive finite values proportional to bubble area.
- donut: exactly one entry in `series`. Unique nonempty string labels, finite nonnegative slices with positive total.
- heatmap: one series per column. Unique nonempty string labels, finite cells, optional `show_values`.
Donut and heatmap reject nulls and grouping.

### Waterfall and beeswarm

Use distinct columns for each key. Both require nonempty string `label_key` and finite numeric `value_key` fields. Omit series and grouping.

Waterfall: 1–30 uniquely named signed steps in order. Required finite `baseline`, `baseline_label` and `total_label` (1–40 characters).
The server adds steps to baseline. Omit total. Optional `baseline_note`, `total_note` and nullable `detail_key` text (≤40 characters).

<chart kind="waterfall" ref="cr_0123456789ab" label_key="step" value_key="change" baseline="1200" baseline_label="Opening balance" total_label="Closing balance" value_format="currency" currency="USD" title="Balance changes" />

For a beeswarm, repeat the category (`label_key`) for each observation and plot its numeric measurement (`value_key`) in the original units. Keep every point, including ties. Use up to 20 categories in first-seen order and 6,000 points.
Use `x_label` (≤60) for the measure and units, and optional `detail_key` for nullable hover text (≤80). Only add color for a meaningful second measurement.
With `color_key` (0–1 or null), include `color_low_label` and `color_high_label` (1–20 each), optionally `color_label` (≤40). Otherwise omit color fields.

<chart kind="beeswarm" ref="cr_0123456789ab" label_key="region" value_key="order_value" color_key="discount_share" color_low_label="No discount" color_high_label="Full discount" color_label="Discount" x_label="Order value" value_format="currency" currency="USD" title="Order values by region" />

## Combo only

Use categories and data arrays instead of rows or ref.

<chart>{"kind": "combo", "title": "Revenue and target", "categories": ["Jan", "Feb"], "series": [{"name": "Revenue", "type": "bar", "data": [10, 12]}, {"name": "Target", "type": "line", "data": [11, 11]}]}</chart>

Require title (1–120 characters), 1–100 unique nonempty category labels (≤120 each), 1–6 series with unique nonempty name (≤120), type bar|line|area and one finite number or null per category.
All series share an axis and optional unit (≤24). Use regular intervals and percentages from 0 to 100. Optional stacked (default false) requires complete nonnegative bar series only. Limit 64 KiB.

## Optional line and bar features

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
