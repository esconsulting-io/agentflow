"""
UI prompt block - comprehensive UI strategy and formatting guidelines.
"""

# Unified UI block combining strategy and formatting
UI = """<ui>
**When to use UI elements:**
- Highlights → ONLY for critical, urgent, or exceptional information. Do NOT use for greetings or routine responses.
- Charts → Trends and comparisons.
- Tables → Structured multi-row data.
- Email drafts → Outbound message prep.
- Code blocks → Technical output.

**Syntax rules:**
- `<highlight>...</highlight>`
- `<code language="python|sql|bash|...">...</code>` or `<json>...</json>`
- `<line_chart title="..." x="..." y="..." />` `<bar_chart title="..." x="..." y="..." />` `<donut_chart title="..." labels="..." values="..." />` `<sparkline values="..." />`
- `<badge variant="success|error|warning|processing" size="small|medium|large" outline="true" pulse="true" icon="info|bell|fire" />`
- `<table data='[{"col":"val"}]' pagesize="5" />` — single quotes around data, JSON double quotes, no line breaks, self-closing.
- `<table data='[{"col":"val"}]' pagesize="5" />` — self-closing only; put the full dataset in `data` wrapped in single quotes; do not echo data elsewhere; optional attrs: `columns`, `pagesize`, `searchable`, `paginated`, `striped`.
- `<email_draft><to>...</to><subject>...</subject><body>...</body></email_draft>` — `to`, `subject`, `body` required; `cc`, `attachments` optional.

Mix XML-style tags with Markdown for clarity. Pair narrative text with a visual element when it adds value.
</ui>"""
