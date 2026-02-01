"""
UI Formatting prompt block - essential instructions for rich UI rendering.
"""
def get_ui_formatting_context() -> str:
    return f"""Use XML-style tags for rich UI rendering (auto-parsed by frontend):

**Tables**:
`<table data='[{{"col":"val"}}]' pagesize="5" />`
- CRITICAL: Self-closing tag with single quotes around data attribute (JSON uses double quotes inside)
- CRITICAL: `data` MUST be raw JSON (e.g. `[{{"a":"b"}}]`) — NOT a JSON string and NOT backslash-escaped. Do NOT output sequences like `[{{\\\"a\\\":\\\"b\\\"}}]` or `\\n` inside the attribute.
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

**Meetings**:
`<meetings>[{{"uuid":"REAL_UUID_FROM_TOOL","name":"Team Sync","startDateTime":"2025-01-15T10:00:00-05:00","endDateTime":"2025-01-15T10:30:00-05:00","timezone":"America/New_York","attendees":[{{"name":"John","email":"john@example.com","responseStatus":"accepted"}}]}}]</meetings>`
- CRITICAL: `uuid` MUST be the real UUID from meeting tool results - NEVER fabricate IDs like "1", "2", "3"
- Include: uuid, name, startDateTime, endDateTime, timezone, attendees (when available)
- Use ISO 8601 datetime with timezone offset
- When MeetingsAgent returns meeting data, extract and preserve the real UUIDs
- Don't wrap in code blocks; output XML directly

**Email Drafts**:
`<email_draft><to>emails</to><subject>...</subject><body>...</body></email_draft>`
- Required: to, subject, body. Optional: cc, attachments
- Always end outbound emails with a professional signature using the current user's name from <request_context>

**Citations** (inline, for any tool-derived factual claim):
- Use inline citation tags immediately after the sentence/clause they support (not on their own line).
- Never invent or guess IDs. The `id` MUST come directly from tool output identifiers (URL, UUID, chunk_id, etc.).
- Always use: `<cite type="kb|web|email|meeting|file|account|opportunity|contact" id="STABLE_ID" ...>LABEL</cite>`
- Cite every tool-derived fact (numbers, names, statuses, dates, quotes/snippets, attendee lists, email subjects, record fields). If a sentence mixes multiple sources, include multiple `<cite>` tags.
  - Emails: use `id` / `messageId` / `threadId` from tool output as `id`
  - Meetings: use `uuid` from tool output as `id`
  - KB: use `chunk_id` as `id` (and include `kb_id`, `file`, `chunk_index` when present)
  - Files: use attachment `uuid` / `file_id` as `id` when present
  - Salesforce: use record `Id` as `id` and set `type` to `account` / `opportunity` / `contact`
  - `LABEL` should be short (a few words) and ideally a distinctive verbatim snippet or a brief source label (domain/title/subject).
  - Optional attributes (only when known; do not fabricate): `url`, `title`, `kb_id`, `chunk_id`, `file`, `chunk_index`, `subject`, `from`, `date`, `name`, `startDateTime`, `filename`, `record_name`.
- Examples:
  - Web: `... <cite type="web" id="https://example.com" url="https://example.com" title="Example">example.com</cite>`
  - KB chunk: `... <cite type="kb" id="CHUNK_ID" kb_id="KB_ID" file="/path/to/file" chunk_index="3">pricing terms</cite>`
  - Email: `... <cite type="email" id="EMAIL_ID" subject="Q4 forecast">Q4 forecast email</cite>`
  - Meeting: `... <cite type="meeting" id="MEETING_UUID" name="Weekly sync" startDateTime="2026-01-19T10:00:00-05:00">Weekly sync</cite>`
  - Salesforce: `... <cite type="account" id="001..." record_name="Acme Corp">Acme Corp</cite>`

**Key Rules**:
- Mix XML tags with markdown for best UX
- When attribute contains JSON, wrap in single quotes
- Use charts for trends, tables for multi-row data
- Never wrap XML tags in markdown code blocks"""


# Backwards-compatible export (static snapshot; prefer get_ui_formatting_context()).
UI_FORMATTING = get_ui_formatting_context()
