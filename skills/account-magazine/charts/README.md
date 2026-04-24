# Chart Templates

SVG chart templates for magazine pages. Each is self-contained, uses CSS variables from the account theme for theming, and works inside the sandboxed iframe.

## Which chart for which data

| Chart | Template | Best for | Data source |
|-------|----------|----------|-------------|
| Bar chart | [bar-chart.svg](bar-chart.svg) | Deal stages, category comparisons | `get_account_information` → open opportunities |
| Donut chart | [donut-chart.svg](donut-chart.svg) | Proportional breakdowns | Any categorical split |
| Sparkline | [sparkline.svg](sparkline.svg) | Trends over time | `metricsAggregated` meeting/email counts |
| Word cloud | [word-cloud.svg](word-cloud.svg) | Contact title/role distribution | `key_contacts` → title, metrics, customFields |
| Gauge | [gauge.svg](gauge.svg) | Health score, completion % | `get_account_health` or `healthFlag` |

## Data modes

There are two ways to populate a chart. Pick based on whether the arithmetic is trivial enough for you to do correctly by hand.

### Inline (you substitute `DATA_*` yourself)

Load the template, compute the values, substitute them into the SVG, and emit the inline SVG directly in the magazine HTML.

```python
load_skill("account-magazine", file_path="charts/gauge.svg")
```

Use this path when the math is obvious and you won't make mistakes:
- **Single-value gauges** — one `DATA_DASH = (pct / 100) * 251`
- **Donuts with ≤3 segments** where you already know the percentages
- **Bar charts with ≤6 bars** where you can hand-pick heights relative to the tallest bar

### Cache-ref (backend renders)

Emit a `chart-slot` div that references a `cache_id`. The backend resolves the cache, computes geometry deterministically, and replaces the div with inline SVG before the HTML reaches the iframe.

```html
<div class="chart-slot" data-chart="sparkline" data-ref="cr_abc123"></div>
```

Use this path whenever the arithmetic is tedious or error-prone:
- **Sparklines** of any length — polyline coordinates are painful to compute by hand
- **Word clouds** — grid layout with font-size scaling
- **Donuts/bars with computed proportions** — when values come from tool output and need normalizing
- **Any chart whose data came from a `cache_id`** — just forward the reference

### Quick reference

| Chart type | Inline? | Cache-ref? | Expected cache shape |
|---|---|---|---|
| `gauge` | Yes (single value) | Yes | `{percent: number, value?: string, label?: string, color?: string}` or a bare number |
| `donut` | Yes (≤3 hand-picked) | Yes | `{segments: [{label?: string, value: number}, ...]}` (max 3) |
| `bar` | Yes (≤4 hand-picked) | Yes | `{items: [{label: string, value: number}, ...]}` (max 4) |
| `sparkline` | Rarely | Prefer cache-ref | `[number, ...]` or `{values: [number, ...]}` |
| `word_cloud` | Rarely | Prefer cache-ref | `[{text: string, size?: number, fill?: string}, ...]` (max 6) |

The backend renderer supports exactly the five chart types above — `data-chart` must match one of them.

## Usage

1. Load the specific template you need: `load_skill("account-magazine", file_path="charts/sparkline.svg")`
2. Either substitute `DATA_*` placeholders inline, or emit a `<div class="chart-slot">` that references a cache id
3. CSS variables from the account theme the chart automatically
