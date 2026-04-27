# Magazine Charts

Five chart types render on magazine pages via `chart-slot` divs. The backend replaces each slot with inline SVG before the HTML reaches the iframe.

Use `data-ref` when you have a real cached tool result whose payload is chart-shaped:

```html
<div class="chart-slot" data-chart="sparkline" data-ref="cr_abc123"></div>
```

Use `data-values` when the chart uses a tiny payload derived from direct tool output:

```html
<div class="chart-slot" data-chart="bar" data-values='{"items":[{"label":"Discovery","value":3}]}'></div>
```

Do not put whole tool results into `data-values`; shape only the numbers/labels needed by the chart. Use a single-quoted attribute and HTML-escape apostrophes, ampersands, and angle brackets inside labels.

## Supported chart types

| Type | Best for | Expected payload shape |
|---|---|---|
| `sparkline` | Trends over time | `[number, ...]` or `{values: [number, ...]}` |
| `donut` | Proportional breakdowns (≤3 segments) | `{segments: [{label?: string, value: number}, ...]}` |
| `bar` | Category comparisons (≤4 bars) | `{items: [{label: string, value: number}, ...]}` |
| `gauge` | Health score, completion % | `{percent: number, value?: string, label?: string, color?: string}` or a bare number |
| `word_cloud` | Contact title / role distribution (≤6) | `[{text: string, size?: number, fill?: string}, ...]` or `{words: [...]}` |

`data-chart` must match one of those names exactly.

Additional aliases are accepted for common cached tool outputs:
- `sparkline`: `{trajectory: [number, ...]}`
- `gauge`: `{health_score: number, ...}` or `{churn_score: number, ...}`

## Where the SVG lives

Everything is in `framework/streaming/magazine_chart_renderer.py`. No template files — each renderer is a Python function that returns an SVG string via f-string. To tweak a chart's shape, edit the function.

## Styling contract

- **Typography** is locked to `Inter, Arial, sans-serif` so magazine charts read as the same object as charts elsewhere in the snc-spa app. The magazine HTML must include Inter in its Google Fonts `<link>`; the SKILL covers this.
- **Colors and text fills** inherit from the magazine theme via CSS variables (`--accent`, `--accent-muted`, `--text-primary`, `--text-secondary`), so charts stay cohesive with the spread they appear on. `gauge` additionally accepts an explicit `color` in its cache payload.

## Error handling

Cache miss, unknown chart type, or invalid data shape → the middleware emits a neutral dashed-rectangle placeholder SVG and logs a `magazine.chart.render_failed` warning. The magazine layout stays intact; the user sees a faded chart silhouette instead of a broken `<div>`.
