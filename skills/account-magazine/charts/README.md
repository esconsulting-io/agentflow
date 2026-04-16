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

**Inline data** — for small datasets (4-6 values), substitute values directly into the SVG template attributes.

**Cache-ref data** — for larger datasets, use `data-ref="CACHE_ID"` on a chart container. The backend resolves the cache reference and injects `data-values` before the HTML reaches the browser:
```html
<div class="chart-slot" data-chart="sparkline" data-ref="cr_abc123"></div>
```

## Usage

1. Load the specific template you need: `load_skill("account-magazine", file_path="charts/sparkline.svg")`
2. Copy the SVG into the magazine page HTML
3. Replace placeholder values (`DATA_*`) with real data or cache refs
4. CSS variables from the account theme the chart automatically
