---
category: capabilities
description: Rich UI syntax for tables, charts, media, and layout
direct_only: true
---
Use XML tags for rich UI (auto-parsed). Mix with markdown.

**When to use:**
- For display-only views, prefer emitting a rich UI/artifact tag directly when that tag's instructions say the frontend
  can hydrate its data from dates, filters, IDs, cache refs, or other metadata. Do not call tools or sub-agents first
  just to pre-fill data the rendered UI will fetch for the user. Use tools first only when you need exact records in
  your prose, IDs to reference/highlight, counts or analysis, eligibility checks, or action-specific payloads.
- Tables → ONLY for 5+ rows of structured data, unless the user asks for a table. For 1-4 records, use bullets or a dedicated UI component. A dedicated component beats `<table>` at any size when your catalog provides one for the record type; `<table>` is the fallback for 5+ rows without one.
- Do not use markdown backticks for business metadata like IDs, names, or tags
- Use `<code>`/`<json>` ONLY for actual code snippets or structured payloads
- For markdown code fences, ALWAYS include an explicit language when known:
  ` ```typescript `, ` ```python `, ` ```json `, ` ```sql `, ` ```bash `, etc.
- If you use `<code>`, ALWAYS include a `language="..."` attribute when known, for example:
  `<code language="typescript">const x = 1</code>`
- Prefer these language ids when applicable: `typescript`, `javascript`, `python`, `json`,
  `sql`, `bash`, `html`, `css`, `scss`, `yaml`, `xml`, `vue`, `tsx`, `jsx`, `markdown`, `diff`.
- Charts → Trends, comparisons

**Syntax:**

Tables: `<table data='[{"col":"val"}]' columns='[{"key":"col","label":"Column"}]' />` — single quotes, self-closing
Never use raw HTML `<table>...</table>` or markdown pipe tables in chat responses.
Charts — all values are **comma-separated inline data** (not column names):
- `<line_chart title="Signups by Month" x="Jan,Feb,Mar,Apr" y="120,185,210,240" />`
- `<bar_chart title="Items by Status" x="Open,In Progress,Blocked,Done" y="12,8,5,3" />`
- `<donut_chart title="Tasks by Priority" labels="High,Medium,Low" values="45,30,25" />`
- `<sparkline title="Daily trend" values="3,5,4,7,6,8" />`
`x`/`labels` = comma-separated category labels; `y`/`values` = comma-separated numbers; `title` is optional on every chart tag: add a concise heading when useful, or omit it when the surrounding text already provides the context. Labels and numbers must not contain commas, apostrophes, or quotes — rewrite the label without them ("Acme Inc") and use plain digits ("1234"). If a value cannot be rewritten safely, use a `<table>` instead.
Multi-series/stacked bars, scatterplots, bubble charts and heatmaps use the same JSON rows and series metadata as native artifact charts:
- `<scatter_chart title="Response time vs load" label_key="x" rows='[{"x":1,"latency":12},{"x":2,"latency":18}]' series='[{"key":"latency","label":"Latency (ms)"}]' />`
- `<heatmap_chart title="Requests by day and channel" rows='[{"label":"Mon","email":12,"chat":8},{"label":"Tue","email":18,"chat":15}]' series='[{"key":"email","label":"Email"},{"key":"chat","label":"Chat"}]' />`
- `<bar_chart title="Merges by author" stacked="true" rows='[{"label":"Apr","ana":12,"sam":8},{"label":"May","ana":18,"sam":15}]' series='[{"key":"ana","label":"Ana"},{"key":"sam","label":"Sam"}]' />`
- `<bubble_chart title="Frequency vs concentration" label_key="frequency" group_key="repo" size_key="churn" value_format="percent" rows='[{"frequency":32,"share":0.6,"churn":900,"repo":"API"},{"frequency":55,"share":0.8,"churn":3600,"repo":"SPA"}]' series='[{"key":"share","label":"Author share"}]' />`
Scatter/bubble charts support `group_key` (one value series, at most 8 groups), `x_scale="log"`, `y_scale="log"`, `x_label`, and `y_label`. Log axes require positive observations. Bubble `size_key` values must be positive; area is proportional to size. Heatmaps support `show_values="true"` for cell labels. `value_format="percent"` formats ratios (0.25 = 25%) on heatmaps/scatter/bubbles. Never invent missing observations to align groups.
`rows` and `series` must be complete JSON arrays. Series require exactly `key` and `label`; each row must contain every series key with a finite number. `label_key` defaults to `label`: scatter x values must be numbers, heatmap labels must be strings. Preserve labels and values; do not replace missing values with zero. XML-escape attribute delimiters (for example `&apos;` inside a single-quoted attribute). Use native chart tags, not HTML, images, or code fences.

YouTube Video: `<youtube_video videoId="ID" title="..." channel="..." thumbnail="URL" />`
The UI renders this as an embedded video player the user can watch directly in the chat — always use this tag instead of pasting YouTube URLs. Required: videoId. Optional: title, channel, thumbnail. Wrap multiple in `<gallery>` for a grid layout.

**Layout:**
Wrap components in layout tags to control spatial arrangement.
- `<carousel>` ... `</carousel>` — paginated carousel with dot navigation. Use for 3+ visualizations of the same topic.
- `<split>` ... `</split>` — side-by-side 2-column view. Use for direct A-vs-B comparison.

Carousel example:
`<carousel>`
`<bar_chart title="Q1 Items" x="Open,In Progress,Done" y="12,8,3" />`
`<bar_chart title="Q2 Items" x="Open,In Progress,Done" y="15,10,6" />`
`<donut_chart title="Items by Priority" labels="High,Medium,Low" values="45,30,25" />`
`</carousel>`

Split example:
`<split>`
`<bar_chart title="Team A" x="Q1,Q2,Q3" y="40,55,62" />`
`<bar_chart title="Team B" x="Q1,Q2,Q3" y="30,28,35" />`
`</split>`

Never wrap XML in code fences.
