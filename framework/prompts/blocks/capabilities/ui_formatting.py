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
- Rules:
  - Always emit a self-closing `<table />` XML tag; do not use Markdown tables or code fences.
  - Put the entire dataset in the `data` attribute, wrapped in single quotes so JSON double quotes remain intact.
  - Do not echo the dataset anywhere else; the only occurrence of the data must be inside the `data` attribute.
  - Optional attributes (single-quoted if containing JSON): `columns`, `pagesize`, `searchable`, `paginated`, `striped`.
  - Prefer JSON array-of-objects; CSV is allowed as a fallback. Do not use double quotes around the `data` attribute unless all inner quotes are converted to single quotes (not recommended).

**Email Drafts:**
- `<email_draft><to>recipients</to><subject>subject</subject><body>content</body><cc>cc_recipients</cc><attachments>files</attachments></email_draft>`
- Rules: `to`, `subject`, `body` required. `cc`, `attachments` optional. Recipients are comma-separated email addresses. Supports **bold**, *italic*, [links](url).

**Calendars:**
- Emit a `<calendar>...</calendar>` XML tag with a JSON body. Do not use code fences.
- JSON shape:
  - `title`: optional string
  - `currentDate`: YYYY-MM-DD (optional; defaults to today)
  - `view`: "list" or "month" (optional; default "list")
  - `events`: array of objects with:
    - `id`: string
    - `title`: string
    - `date`: YYYY-MM-DD
    - `startTime`, `endTime`: strings like "10:00 EDT" (optional)
    - `location`: string (optional)
    - `type`: "meeting" | "deadline" | "reminder" | "event" (optional; use "meeting" for meetings)

Example:

<calendar>
{
  "title": "This week's meetings",
  "currentDate": "2025-09-15",
  "view": "list",
  "events": [
    { "id": "1", "title": "Daily Sync", "date": "2025-09-15", "startTime": "10:00 EDT", "endTime": "10:30 EDT", "type": "meeting" },
    { "id": "2", "title": "Stand Up", "date": "2025-09-15", "startTime": "15:00 EDT", "endTime": "15:30 EDT", "type": "meeting" }
  ]
}
</calendar>

**Meetings:**
- Emit a `<meetings>...</meetings>` XML tag with a JSON body. Do not use code fences.
- JSON can be:
  - an array of meetings, or
  - an object with `meetings`: [...], or
  - an object with `results`: [...]
- Each meeting supports:
  - `name`: string
  - `startDateTime`: ISO 8601 with timezone (e.g., "2025-09-15T10:00:00-04:00")
  - `endDateTime`: ISO 8601 (optional)
  - `timezone`: IANA name like "America/New_York" (optional but recommended)
  - `attendees`: array of strings (optional)
  - `uuid`: string (optional)

Example:

<meetings>
[
  {
    "name": "Daily Sync",
    "startDateTime": "2025-09-15T10:00:00-04:00",
    "endDateTime": "2025-09-15T10:30:00-04:00",
    "timezone": "America/New_York",
    "attendees": ["Alec", "Andy", "Chafik", "You"]
  },
  {
    "name": "Afternoon Stand Up",
    "startDateTime": "2025-09-15T15:00:00-04:00",
    "endDateTime": "2025-09-15T15:30:00-04:00",
    "timezone": "America/New_York"
  }
]
</meetings>

**Notes:**
- Do not wrap these tags in markdown code blocks; output them directly in the assistant message.
- Do not echo the dataset outside the tag.
- If you choose a tabular listing instead, use the `<table .../>` rules previously provided (single-quoted data JSON).
- For tool calls (not XML), call `calendar_search` or `meetings` and return the same meeting objects; the UI will render slats automatically.

**Themes:** `modern`, `success`, `warning`, `error`, `processing`

**Usage Tips:**
- When an attribute contains JSON, wrap the attribute value in single quotes and keep inner JSON double quotes; do not wrap XML tags in code fences or duplicate large datasets outside attributes.
- Mix tags with markdown.
- Use charts for trends/comparisons, code blocks for technical responses.
- **IMPORTANT**: Only use `<highlight>` tags when you need to strongly emphasize critical information (e.g., urgent warnings, dramatic changes, or truly exceptional data points). For simple greetings, casual responses, or routine information, do NOT use highlights. Reserve them for genuine emphasis.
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
