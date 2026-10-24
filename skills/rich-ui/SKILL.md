---
description: Full grammar for chat charts, tables, metrics, and layout tags. Load before writing a chart type or option beyond a basic line/bar chart or plain table, binding a tool dataset with ref, or when a view tag came back with validation feedback.
agents:
  - MainAgent
tags:
  - charts
  - tables
  - ui
---

# Rich UI tags

All chart, table, and metric tags are self-closing and take exactly one data source: `ref="cr_…"` (a tool dataset)
or `rows='[…]'` (small data you wrote). A tag with both or neither is rejected. Only chat replies render these tags.

## Data sources

**Dataset (`ref`).** When a tool result includes a dataset profile and `cache_id`, bind views to it. Encodings name
columns from the profile, exactly as written there. One ref can drive several views in the same reply. Never add
`rows` beside `ref`, and never put a `cr_…` id in `<artifact ref>`.

**Narrating a dataset.** State the period from the profile's `covered_range` (or `time_range`), never a wider one.
Periods in `partial_periods` are incomplete: don't call them lows, peaks or a trend.

**Inline (`rows`).** A complete JSON array of objects. Each row holds the `label_key` field and every series key.

## Charts

Every chart takes `title`, `label_key` (default `label`) and `series` (1–8 objects with exactly `key` and `label`;
keys and labels unique and different from `label_key`). Series values must be finite numbers. Max 2,000 rows.

| Tag | Use | label_key values | Extra attributes |
|---|---|---|---|
| `line_chart` | trends over an ordered axis | nonempty strings (dates as strings) | — |
| `bar_chart` | category comparisons | nonempty strings | `stacked="true"` |
| `donut_chart` | share of a whole | nonempty strings | exactly one series; values ≥ 0 with a positive total; no nulls |
| `scatter_chart` | relationship between two numbers | numbers | `group_key`, `x_scale`/`y_scale="log"`, `x_label`, `y_label`, `value_format` |
| `bubble_chart` | scatter plus a size measure | numbers | as scatter, plus required `size_key` (positive; area ∝ size) |
| `heatmap_chart` | two-way grid | nonempty strings | `show_values="true"`, `value_format`; no nulls |
| `sparkline` | tiny inline trend | — | `values="3,5,4,7"` only; no `ref` |

- `value_format` (`number` | `percent`, where percent takes ratios: 0.25 = 25%) applies only to scatter, bubble and
  heatmap charts.
- `group_key` colors points by a string column: at most 8 groups, exactly one series. Never invent observations to
  align groups.
- Log axes require strictly positive values.
- Null series values render as gaps in line, bar, scatter, and bubble charts; they are rejected in donut, heatmap,
  and metric. Labels, group values and bubble sizes can never be null.
- Charts do not accept `format` or `currency`.

## Tables

`<table ref="cr_…" columns='[…]' searchable="true" sortable="true" caption="…" />`
- `columns` (optional with `ref`; omit to show every column): 1–20 objects
  `{"key": "...", "label": "...", "format"?: "text" | "number" | "currency" | "percent", "currency"?: "USD"}`.
  `currency` is a three-letter uppercase code and only goes with `format: "currency"`. Values in a numeric-format
  column must be numbers or null. A plain list of names is invalid.
- `sortable` defaults to `true`, `searchable` to `false`. `row_key` names a column whose values are unique
  nonempty strings.
- With inline `rows`, `columns` is required, rows are capped at 2,000, and each row needs a unique `row_key`
  value (default `id`). A `ref` table has no row cap.
- Use for 5+ rows. Prefer a dedicated record component when the catalog has one.

## Metric

`<metric ref="cr_…" label="Total revenue" aggregate="sum" field="revenue" format="currency" currency="USD" />`
- `aggregate`: `count` (no `field`), `sum`, `average`, `min`, `max`. The field must be numeric with no nulls, over at
  most 2,000 rows; aggregate larger datasets in the tool first.
- `format`: `text` | `number` | `currency` | `percent`; `tone`: `neutral` | `positive` | `warning` | `critical`.
- Ref only: for a number you computed yourself, state it in prose.

## Layout

- `<split>` … `</split>`: exactly two views side by side, for A-vs-B.
- `<carousel>` … `</carousel>`: 3+ related views, paged.

## Attribute quoting

- Wrap JSON attributes in single quotes.
- Attribute values are entity-decoded before JSON parsing. Inside a JSON string write a double quote as `\"`, never
  `&quot;`. Write an apostrophe as `&apos;`.
- `<` and `>` inside quoted values are fine. An unbalanced quote leaves the tag open, and it is rejected.

## Worked example: one dataset, three views

The tool returned `cache_id: cr_0123456789ab` with columns `week` (temporal), `region` (string), `revenue` (numeric).

```
Revenue grew 18% over the year, peaking in week 47.
<metric ref="cr_0123456789ab" label="Total revenue" aggregate="sum" field="revenue" format="currency" currency="USD" />
<line_chart ref="cr_0123456789ab" title="Weekly revenue" label_key="week" series='[{"key":"revenue","label":"Revenue"}]' />
<table ref="cr_0123456789ab" columns='[{"key":"week","label":"Week"},{"key":"revenue","label":"Revenue","format":"currency","currency":"USD"}]' searchable="true" />
```

Comparing categories from the same kind of dataset:
`<bar_chart ref="cr_…" title="Revenue by region" label_key="region" series='[{"key":"revenue","label":"Revenue"}]' />`.
A donut binds the same way: `<donut_chart ref="cr_…" label_key="region" series='[{"key":"revenue","label":"Revenue"}]' />`.

Every number in the prose comes from the dataset profile.

## Repairing validation feedback

| Feedback | Fix |
|---|---|
| Unknown field | Use a column name exactly as it appears in the profile. |
| Unsupported attribute | Use only the valid attributes the feedback lists for that tag. |
| Non-numeric series | Choose a numeric column, or move the field to `label_key` / `group_key`. |
| Over 2,000 rows | Re-run the tool at a coarser grain or with fewer groups, then bind the new `cache_id`. |
| Nulls in donut/heatmap/metric | Use a chart type that shows gaps, or query with nulls filtered at the source. |
| Not a cached result issued in this conversation | Re-run the source tool here and bind the `cache_id` it returns. |
| Tag never closed | Close it with `/>` and fix unbalanced quotes. |
| No data source | Add `ref` or inline `rows`. |
