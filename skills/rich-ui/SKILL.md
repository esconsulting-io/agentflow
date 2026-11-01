---
description: Advanced chat chart and table options beyond the core forms — donut, scatter, bubble and heatmap charts, log axes, value formats, table row keys, metric tone, split/carousel layout, and repairing view-tag feedback.
agents:
  - MainAgent
tags:
  - charts
  - tables
  - ui
---

# Rich UI: advanced options

The core prompt already covers `line_chart`, `bar_chart` (`group_key`, `stacked`, `horizontal`), `table` columns and
`metric` totals, with `ref` or inline `rows`. This skill adds the rest. Every tag still takes exactly one data
source, `ref="cr_…"` or `rows='[…]'`, uses only the attributes listed, and takes at most 2,000 rows for charts (a ref-bound
`line_chart` has no row cap).

## More charts

| Tag | label_key values | Attributes beyond `title`, `label_key`, `series` |
|---|---|---|
| `donut_chart` | nonempty strings | exactly one series; values ≥ 0 with a positive total; no nulls |
| `scatter_chart` | numbers | `group_key` (≤ 8 groups, one series), `x_scale`/`y_scale="log"`, `x_label`, `y_label`, `value_format` |
| `bubble_chart` | numbers | as scatter, plus required `size_key` (positive; area ∝ size) |
| `heatmap_chart` | nonempty strings | `show_values="true"`, `value_format`; no nulls |
| `sparkline` | — | `values="3,5,4,7"` only; no `ref` |

`<donut_chart ref="cr_…" label_key="region" series='[{"key":"revenue","label":"Revenue"}]' />`
`<scatter_chart ref="cr_…" label_key="deals" group_key="region" y_scale="log" series='[{"key":"revenue","label":"Revenue"}]' />`

- `value_format` (`number` | `percent` | `currency`) works on every chart; percent takes ratios (0.25 = 25%) and
  `currency` needs `currency="USD"` (an ISO 4217 code). Charts never take `format`.
- Log axes need strictly positive values. Never invent observations to align groups.
- Null series values are gaps in line, bar, scatter and bubble charts and are rejected in donut, heatmap and metric.
  Labels, group values and bubble sizes are never null.

## Forecast bands (line_chart)

Chart a `forecast_timeseries` result: give series a `role` (`actual` or `forecast`) and add `bands`, 1–3 objects
`{"for": <forecast series key>, "lower": <column>, "upper": <column>, "label": "<level>% interval"}`:

`<line_chart ref="cr_…" label_key="date" series='[{"key":"actual","label":"Actual","role":"actual"},{"key":"forecast","label":"Forecast","role":"forecast"}]' bands='[{"for":"forecast","lower":"lo80","upper":"hi80","label":"80% interval"},{"for":"forecast","lower":"lo95","upper":"hi95","label":"95% interval"}]' />`

- Every row needs lower ≤ forecast ≤ upper; bands are null exactly where the forecast is null; wider levels contain
  narrower ones; the forecast starts at the last actual row with the same value. The tool's output already does this.
- A chart with bands keeps the 2,000-row limit. Quote the tool's `note` (model and holdout error) when you describe it.

## Annotations (line_chart, bar_chart)

`annotations` is a JSON array of up to 12 entries, with ref or inline rows, alongside group_key, forecasts and long
series:

- `{"type":"event","at":<label value>,"label":<1–40 chars>,"detail":<optional, ≤160 chars>}`
- `{"type":"range","from":<label value>,"to":<label value>,"label":<1–40 chars>,"detail":<optional>}`
- `{"type":"target","value":<number>,"label":<1–40 chars>}`

On a date axis, `at`/`from`/`to` are dates within the data's range; on a category axis they are existing
`label_key` values. `from` comes before `to`. A target lies within the data's range extended by half of it (by half the value, at least 0.5, when every value is equal). Labels
are plain text. Annotate only with events, causes and targets the user or a tool provided; never attribute a cause
to a spike or dip you weren't told about.

`<line_chart ref="cr_…" label_key="period" series='[{"key":"revenue","label":"Revenue"}]' annotations='[{"type":"event","at":"2025-06-03","label":"Checkout outage","detail":"Reported by the ops tool"},{"type":"range","from":"2025-11-24","to":"2025-12-01","label":"Holiday promo"},{"type":"target","value":60000,"label":"Weekly goal"}]' />`

## Charts in reports

A report's ```` ```chart ```` block is the same chart as one JSON object: `type` (`line`, `bar`, `donut`, `scatter`,
`bubble`, `heatmap`; an area chart is `line`, a pie is `donut`, and radar is unavailable, so use a grouped bar),
optional `title`, and the tag's attributes as JSON values, with `"ref"` or `"rows"`. The saved report snapshots a
ref's rows, so the 2,000-row limit applies to every report chart: aggregate long series in the tool first.
A forecast uses the `report_chart` from its summary; annotations follow the rules above.

## Tables and metrics

- `sortable` defaults to `true`, `searchable` to `false`; `caption` is a short note. `row_key` names a column of
  unique nonempty strings. With inline `rows`, `columns` is required, rows are capped at 2,000, and each row needs a
  unique `row_key` value (default `id`).
- Numeric-format columns hold numbers or null; `currency` only goes with `format: "currency"`.
- Metric `tone`: `neutral` | `positive` | `warning` | `critical`. `count` takes no `field`; other aggregates need a
  numeric field without nulls over at most 2,000 rows. Metric is ref only.

## Layout

- `<split>` … `</split>`: exactly two views side by side, for A-vs-B.
- `<carousel>` … `</carousel>`: 3+ related views, paged.

## Attribute quoting

- Wrap JSON attributes in single quotes. Values are entity-decoded before JSON parsing: inside a JSON string write a
  double quote as `\"`, never `&quot;`; write an apostrophe as `&apos;`.
- `<` and `>` inside quoted values are fine. An unbalanced quote leaves the tag open, and it is rejected.

## Repairing validation feedback

| Feedback | Fix |
|---|---|
| Unknown field | Paste the column's `series_entry` from the profile unchanged, or use the name exactly as listed. |
| Annotation shape or range | Use the shapes above with dates or labels from the data. |
| Unsupported attribute | Use only the valid attributes the feedback lists. |
| Repeated label_key value | Add `group_key` for long-format rows, or aggregate in the tool. |
| Series differ by more than 50× | Put each measure in its own chart (one unit or scale per chart). |
| Non-numeric series | Choose a numeric column, or move the field to `label_key` / `group_key`. |
| Over 2,000 rows | Re-run the tool at a coarser grain or with fewer groups, then bind the new `cache_id`; a long time series can use a ref-bound `line_chart`. |
| Nulls in donut/heatmap/metric | Use a chart that shows gaps, or query with nulls filtered at the source. |
| Not a cached result issued in this conversation | Re-run the source tool here and bind the `cache_id` it returns. |
| Tag never closed | Close it with `/>` and fix unbalanced quotes. |
| No data source | Add `ref` or inline `rows`. |
