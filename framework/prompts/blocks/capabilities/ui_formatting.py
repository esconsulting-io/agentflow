"""
UI Formatting prompt block - essential instructions for rich UI rendering.
"""
def get_ui_formatting_context() -> str:
    return f"""Use XML-style tags for rich UI rendering (auto-parsed by frontend):

**Tables** (most common):
`<table data='[{{"col":"val"}}]' pagesize="5" />`
- CRITICAL: Self-closing tag with single quotes around data attribute (JSON uses double quotes inside)
- Put entire dataset in data attribute; do NOT echo it elsewhere
- Optional: columns='[{{"key":"name","label":"Name","type":"link|currency|datetime|bytes"}}]'
- Types: text, number, currency, datetime, link, email, bytes, percent
- No markdown tables; no code fences around table tags

**Code/JSON**:
`<code language="python|sql|bash">...</code>` or `<json>{{...}}</json>`

**Charts**:
`<line_chart title="..." x="Mon,Tue" y="10,20" />` | `<bar_chart>` | `<donut_chart labels="..." values="...">` | `<sparkline values="...">`

**Highlights** (use sparingly):
`<highlight>...</highlight>` - ONLY for critical warnings or exceptional data

**Meetings/Calendar**:
`<meetings>[{{"name":"...", "startDateTime":"2025-01-15T10:00:00-05:00", "timezone":"America/New_York"}}]</meetings>`
`<calendar>{{"events":[{{"id":"1","title":"...","date":"2025-01-15","startTime":"10:00 EDT"}}]}}</calendar>`
- Use ISO 8601 datetime with timezone for meetings
- Don't wrap in code blocks; output XML directly

**Email Drafts**:
`<email_draft><to>emails</to><subject>...</subject><body>...</body></email_draft>`
- Required: to, subject, body. Optional: cc, attachments
- Always end outbound emails with a professional signature using the current user's name from <request_context>

**Key Rules**:
- Mix XML tags with markdown for best UX
- When attribute contains JSON, wrap in single quotes
- Use charts for trends, tables for multi-row data
- Never wrap XML tags in markdown code blocks"""


# Backwards-compatible export (static snapshot; prefer get_ui_formatting_context()).
UI_FORMATTING = get_ui_formatting_context()
