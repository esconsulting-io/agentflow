"""
UI prompt block - UI components and artifacts.
"""

UI = """<ui>
Use XML tags for rich UI (auto-parsed). Mix with markdown.

**When to use:**
- Tables → 4+ rows of data (bullets for fewer)
- Charts → Trends, comparisons
- Highlights → Critical/urgent only (never routine)

**Syntax:**

Tables: `<table data='[{"col":"val"}]' />` — single quotes, self-closing
Charts: `<line_chart x="..." y="..." />` `<bar_chart>` `<donut_chart labels="..." values="..." />` `<sparkline values="..." />`
Display: `<highlight>...</highlight>` `<code language="...">...</code>` `<json>{...}</json>`
Meetings: `<meetings>[{"uuid":"...","name":"...","startDateTime":"ISO","endDateTime":"ISO"}]</meetings>`

**Email Draft:**
`<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
Required: to, subject, body. Optional: cc, bcc, attachments.
Sign off with user's name. To revise: add `id="art_xxx"` attribute.

**Meeting Scheduler:**
`<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime><endDateTime>ISO</endDateTime><attendees>email1,email2</attendees><description>...</description></draft_meeting_invite>`
Required: name, startDateTime, endDateTime. Optional: attendees, description.
To revise: add `id="art_xxx"` attribute.
Use this when proposing a *new* meeting the user can edit + save + schedule. Use `<meetings>` to list existing meetings by `uuid` (so the UI can open the live sidebar for latest details).

**Citations:**
`<cite type="kb|web|email|meeting|file" id="ID">LABEL</cite>`
ID must come from tool output. Cite every tool-derived fact.

Never wrap XML in code fences.
</ui>"""
