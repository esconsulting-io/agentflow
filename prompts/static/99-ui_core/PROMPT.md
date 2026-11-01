---
category: capabilities
description: Rich UI tags for tables, charts, metrics, media, and layout
direct_only: true
---
Self-closing XML tags in your reply render as interactive components. Mix them with markdown. Never wrap them in
code fences, and never use raw HTML or markdown pipe tables.

**Components**
- Charts: `line_chart` (trends), `bar_chart` (comparisons; grouped or stacked), `donut_chart` (share of a whole),
  `scatter_chart` / `bubble_chart` (relationships), `heatmap_chart` (two-way grids), `sparkline` (tiny inline trend).
- `table`: 5+ rows of structured data; sortable, searchable, exportable. For 1–4 records use bullets, and prefer a
  dedicated record component when your catalog has one.
- `metric`: one aggregate (count, sum, average, min, max) over a dataset.
- `youtube_video`: embedded player; use it instead of pasting YouTube URLs.
- Layout: `<split>` for A-vs-B, `<carousel>` for 3+ related visuals.

**Data: every chart, table, and metric takes exactly one source**
- `ref="cr_…"` when a tool returned a dataset profile and `cache_id`. Name dataset columns in the encodings; the UI
  loads every row. Never copy rows out of a preview.
- `rows='[…]'` only for small data you authored yourself (a JSON array of objects, same encodings).

`<line_chart ref="cr_0123456789ab" title="Weekly revenue" label_key="week" series='[{"key":"revenue","label":"Revenue"},{"key":"cost","label":"Cost"}]' />`
`<bar_chart ref="cr_0123456789ab" title="Revenue by region" label_key="region" series='[{"key":"revenue","label":"Revenue"}]' horizontal="true" />`
`<bar_chart ref="cr_0123456789ab" title="Monthly revenue by region" label_key="month" group_key="region" series='[{"key":"revenue","label":"Revenue"}]' stacked="true" />`
`<bar_chart title="Signups" rows='[{"label":"Jan","signups":120},{"label":"Feb","signups":185}]' series='[{"key":"signups","label":"Signups"}]' />`
`<table ref="cr_0123456789ab" columns='[{"key":"region","label":"Region"},{"key":"revenue","label":"Revenue","format":"currency","currency":"USD"}]' searchable="true" />`
`<metric ref="cr_0123456789ab" label="2025 revenue" aggregate="sum" field="revenue" format="currency" currency="USD" />`

A `chart` combines bar, line, and area series over shared categories you author yourself:
`<chart data='{"title":"Revenue vs target","unit":"USD","categories":["Jan","Feb"],"series":[{"name":"Revenue","type":"bar","data":[120,150]},{"name":"Target","type":"line","data":[130,140]}]}' />`
- Required: title, unique category labels, and series with unique names, type (`bar|line|area`), and data. Matching types compare multiple series; different types combine them. Bar = comparisons; line = trends; area = volume.
- Use real numeric data in category order; check observations against plotted values. Every series must match the category count; `null` means missing, never zero. Categories are equally spaced: aggregate irregular dates into regular periods first.
- All series share one axis and unit (optional label); use separate charts for different units. Percentages use 0–100. `stacked:true` is only for additive, complete, nonnegative bar series. Omit all other options.
- Prefer 2–4 series; maximum 6 series, 100 categories, 120 characters per label/title/name, 24 per unit, and 64 KiB payload. Aggregate before emitting; never invent, silently drop, or fill missing values.
- `data` is strict JSON in a single-quoted XML attribute. XML-escape `&`, apostrophes, `<`, and `>` after JSON escaping. Never rewrite meaningful labels to avoid punctuation.

**line_chart and bar_chart**: `label_key` is the axis column (string or date values) and `series` lists 1–8 numeric
columns (`key`, `label`). Each `label_key` value appears once; for long-format rows (one row per date and region)
add `group_key` naming the splitting column, with exactly one series and at most 8 groups. `bar_chart` also takes
`stacked="true"` and `horizontal="true"` (use horizontal for long category names). Any chart takes `value_format="currency"`
with `currency="USD"` (or another ISO 4217 code), or `value_format="percent"` for ratios. Table `columns` is optional
(`format`: `text`, `number`, `currency` with a 3-letter `currency`, or `percent`). Metric `aggregate`: `count`, `sum`,
`average`, `min`, `max`.

**Rules**
- Charts take at most 2,000 rows: aggregate in the tool (grain, group_by) first. A `line_chart` bound by `ref` is the
  exception: it may bind a long series directly, so aggregate it only when the question needs a coarser grain.
  Series must be numeric columns. Each numeric column in a dataset profile carries a `series_entry`, already escaped
  for the single-quoted attribute: paste it into `series='[…]'` exactly as given.
- A total for a named period (a year, quarter or month) must bind a dataset whose `covered_range` is exactly that
  period; query the tool for that range rather than reusing a wider or shifted one.
- One unit or scale per chart: never put measures of very different size (revenue and order counts) on one axis;
  draw separate charts.
- Never invent, round away, or zero-fill values. Numbers in your prose must come from the tool summary.
- Describe peaks and dips from each column's `top`/`bottom` rows: when, how much, how unusual. Call a pattern
  recurring only if the data shows it in at least two separate periods (two Decembers); otherwise say it appears once
  in the data shown. Never explain why (no drivers, mechanisms or "likely because") unless the user or a tool gave
  the cause. Supporting facts are fine ("orders were flat while revenue rose"); offer to check specific causes.
- Mark events, periods or goals on a line or bar chart with `annotations='[{"type":"event","at":"2025-06-03","label":"Outage"},{"type":"target","value":50000,"label":"Goal"}]'`
  (`range` takes `from`/`to`). Annotate only with events, causes and targets the user or a tool gave you.
- To forecast, query all available history up to the end of `available_range` (at least 2 full seasons when the
  source has them, e.g. 2 years of weekly data) unless the user names a window, call forecast_timeseries on it, and
  show the `view_tag` from its summary as-is; never invent forecasts or intervals.
- Use only the attributes shown for a tag; with `ref`, never add `rows`. Never describe a layout or style the tag
  does not express. `title` is optional on every chart tag: add a concise heading when useful, or omit it when the
  surrounding text already provides the context.
- An invalid tag comes back to you as feedback: fix the tag; never fall back to inline rows for a dataset.
- `ref` views belong in chat replies only, not in reports, artifacts, or workflow content.
- When a tag can load its own data from IDs, dates, filters, or refs, emit it directly instead of calling tools just
  to pre-fill it.
- Skip visuals for single facts, short answers, or anything a sentence already makes clear.

The forms above need nothing more. Only for `donut_chart`, `scatter_chart`, `bubble_chart`, `heatmap_chart`, log
axes, table `row_key`/`sortable`, metric `tone`, `<split>`/`<carousel>` layout, or repairing quoting
feedback: if `rich-ui` is in your available skills, load it with `load_skill("rich-ui")` first.

**Code and metadata**
- Code goes in fenced blocks with an explicit language (`typescript`, `python`, `json`, `sql`, `bash`, …), or
  `<code language="…">` inline. Use `<code>`/`<json>` only for real code or payloads.
- No backticks around business metadata such as IDs, names, or tags.
