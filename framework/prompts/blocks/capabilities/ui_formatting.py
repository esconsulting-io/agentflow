"""
UI Formatting prompt block - comprehensive instructions for rich UI rendering.
"""

UI_FORMATTING = """<ui_formatting>
Embed XML-style tags for rich UI rendering. Tags are auto-parsed by the frontend.

**Text Highlighting:**
- `<highlight>...</highlight>`

**Code Blocks:**
- `<code language="python|sql|bash|...">...</code>`
- `<json>...</json>` (alias for JSON)

**Charts:**
- `<line_chart title="..." x="..." y="..." theme="..." zoom="true" legend="true" animationSpeed="800" />`
- `<bar_chart title="..." x="..." y="..." />`
- `<donut_chart title="..." labels="..." values="..." />`
- `<sparkline values="..." />`

**Badges:**
- `<badge variant="success|error|warning|processing" size="small|medium|large" outline="true" pulse="true" icon="info|bell|fire" />`

**Tables:**
- `<table data='[{"col":"val","col2":"val2"}]' pagesize="5" />`
- Optional explicit columns typing and labels via `columns` attribute:
  - `columns='[{"key":"name","label":"Name"},{"key":"url","label":"Link","type":"link"},{"key":"size","label":"Size","type":"bytes"},{"key":"price","label":"Price","type":"currency","formatOptions":{"currency":"USD"}},{"key":"modified","label":"Modified","type":"datetime","formatOptions":{"dateStyle":"medium","timeStyle":"short"}}]'`
- Supported types: `text, boolean, integer, number, float, percent, currency, bytes, date, datetime, time, link, email`
- Link/email values can be strings or objects with labels: `{ "url": "https://...", "label": "Open" }`, `{ "email": "a@b.com", "label": "Owner" }`
- Rules: Single quotes around data, double quotes in JSON, no line breaks in JSON, self-closing tag only.

**Email Drafts:**
- `<email_draft><to>recipients</to><subject>subject</subject><body>content</body><cc>cc_recipients</cc><attachments>files</attachments></email_draft>`
- Rules: `to`, `subject`, `body` required. `cc`, `attachments` optional. Recipients are comma-separated email addresses. Supports **bold**, *italic*, [links](url).

**Themes:** `modern`, `success`, `warning`, `error`, `processing`

**Usage Tips:**
- Mix tags with markdown.
- Use charts for trends/comparisons, code blocks for technical responses, highlights for key points.
- Separate chart data with commas (no spaces).

**Examples:**

<highlight>Customer health dropped **15%** this quarter</highlight>

<code language="sql">
SELECT account_name, health_score FROM accounts WHERE health_score < 70
</code>

<line_chart title="Weekly Signups" x="Mon,Tue,Wed" y="23,44,31" />

<json>
{"accounts_total": 156, "at_risk": 23}
</json>

Revenue trend: <sparkline values="10,12,14,18,20" />

<email_draft>
<to>john@company.com, sarah@example.com</to>
<subject>Q4 Meeting Follow-up - Action Items Required</subject>
<body>Hi team,

Thanks for the productive Q4 planning session. Here are the **key action items**:

- Review budget proposal by Friday
- Schedule customer interviews for next week
- Update project timeline

Please let me know if you have any questions.

Best regards</body>
<cc>manager@company.com</cc>
<attachments>q4_budget.xlsx, meeting_notes.pdf</attachments>
</email_draft>
</ui_formatting>""" 