"""
UI prompt block - UI components and artifacts.

Artifact sub-blocks (ARTIFACT_DRAFT_EMAIL, ARTIFACT_DRAFT_MEETING_INVITE) are
exported individually so sub-agents can include only their domain-specific
artifact instructions via build_prompt(blocks=[...]).
"""

# ---------------------------------------------------------------------------
# Artifact sub-blocks (importable by sub-agents)
# ---------------------------------------------------------------------------

ARTIFACT_DRAFT_EMAIL = """**Email Draft:**
`<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
Required: to, subject, body. Optional: cc, bcc, attachments.
When attachments are relevant, include attachment filenames from user-uploaded conversation files.
Preferred attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`; fallback: comma-separated names.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_DRAFT_MEETING_INVITE = """**Meeting Scheduler:**
`<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime><endDateTime>ISO</endDateTime><attendees>email1,email2</attendees><description>...</description></draft_meeting_invite>`
Required: name, startDateTime, endDateTime. Optional: attendees, description.
To revise: add `id="art_xxx"` attribute.
Use this when proposing a *new* meeting the user can edit + save + schedule. Use `<meetings>` to list existing meetings by `uuid` (so the UI can open the live sidebar for latest details)."""

ARTIFACT_DRAFT_SLACK_MESSAGE = """**Slack Draft:**
`<draft_slack_message><channel>...</channel><text>...</text><thread_ts>...</thread_ts><scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at></draft_slack_message>`
Required: channel, text. Optional: thread_ts, scheduled_at.
Use `scheduled_at` only for scheduled Slack delivery and provide it as an absolute ISO 8601 datetime with `Z` or an explicit timezone offset.
Use this when drafting a Slack message for user review/edit before sending or scheduling.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_SLACK_CHANNEL_HISTORY = """**Slack Channel History:**
`<slack_channel_history>{"conversation_id":"C...","thread_ts":null,"messages":[{"ts":"...","thread_ts":"...","text":"...","user":"U...","subtype":null,"bot_id":null,"parent_user_id":null,"reply_count":2,"latest_reply":"..."}],"has_more":false,"next_cursor":null}</slack_channel_history>`
Use this after fetching channel history so users can inspect messages and reply from the sidebar.
Preserve the Slack tool payload verbatim. Do not drop message fields such as `parent_user_id`, `reply_count`, `latest_reply`, `files`, `attachments`, `blocks`, `has_more`, or `next_cursor`.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_SLACK_THREAD_HISTORY = """**Slack Thread History:**
`<slack_thread_history>{"conversation_id":"C...","thread_ts":"...","messages":[{"ts":"...","thread_ts":"...","text":"...","user":"U...","subtype":null,"bot_id":null,"parent_user_id":null,"reply_count":2,"latest_reply":"..."}],"has_more":false,"next_cursor":null}</slack_thread_history>`
Use this after fetching thread replies so users can review and continue the thread from the sidebar.
Preserve the Slack tool payload verbatim. Do not drop message fields such as `parent_user_id`, `reply_count`, `latest_reply`, `files`, `attachments`, `blocks`, `has_more`, or `next_cursor`.
To revise: add `id="art_xxx"` attribute."""

# ---------------------------------------------------------------------------
# Main Agent only: passthrough instructions for sub-agent artifacts
# ---------------------------------------------------------------------------

ARTIFACT_DRAFT_TASK = """**Task Draft:**
`<draft_task>{"name":"...","description":"...","dueAt":"ISO","assignees":[{"userId":"...","email":"..."}],"record":{"id":"...","name":"...","type":"account"}}</draft_task>`
Required: name. Optional: description, dueAt, assignees, record.
If `record` is included, `record.id` is required.
The user can review, edit, and save the task.
Use this only for a normal task the user or team should track.
Do not use `<draft_task>` when the request is for the agent to wake this conversation later, follow up at a specific time, or run on a recurring cadence; use `<draft_scheduled_task>` instead.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_DRAFT_SCHEDULED_TASK = """**Scheduled Task Draft:**
`<draft_scheduled_task>{"name":"...","instructions":"...","scheduleKind":"ONCE","runAt":"ISO","schedule":"0 9 * * 1-5","timezone":"America/New_York"}</draft_scheduled_task>`
Required: name, instructions, scheduleKind.
If `scheduleKind` is `ONCE`, include `runAt`.
If `scheduleKind` is `RECURRING`, include `schedule` and `timezone`.
Use this when the user should review, edit, and save an agent scheduled task that wakes this conversation later.
Use `<draft_scheduled_task>` instead of `<draft_task>` whenever the request is for a future conversation follow-up, a specific future run time, or a recurring cadence.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_DRAFT_ACCOUNT_SUMMARY = """**Account Summary Draft:**
`<draft_account_summary>{"account_id":"...","account_name":"...","summary":"...","recommendations":[...],...}</draft_account_summary>`
Emit after calling the `account_summary` tool. The user can review, edit, and save the summary.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_COMPANY_NEWS = """**Company News:**
After calling the `company_news` tool, emit the full result as a `<company_news>` artifact.
Wrap the tool's JSON output in the tag: `<company_news>{"company_name":"...","summary":"...","sources":[...],...}</company_news>`
To refresh: `<company_news id="art_xxx">...updated data...</company_news>`"""

ARTIFACT_PASSTHROUGH = """**Artifact Passthrough:**
When a sub-agent tool result contains an artifact marker like
`[artifact:type:id:stream_status:has_renderable_payload:renderable_unit_count:renderable_unit_type]`,
include it verbatim in your response where the artifact should appear. Do not regenerate the artifact XML — the artifact already exists. Add natural language context around it."""

# ---------------------------------------------------------------------------
# Composed UI block (used by Main Agent via the "ui" block key)
# ---------------------------------------------------------------------------

UI = (
    """<ui>
Use XML tags for rich UI (auto-parsed). Mix with markdown.

**When to use:**
- Tables → ONLY for 4+ rows of structured data. For 1-3 records, NEVER use a table.
  Instead use bullets or a cite tag + accompanying list, for example:
  `<cite type="account" id="f6cd7aa1-301f-49fb-b8f4-021c8afa8ed5" name="Adams Group">Adams Group</cite> — Account snapshot`
  `- **Owner:** Andy Swansburg`
  `- **Industry:** Agriculture`
  `- **Type:** Competitor`
  `- **Created:** 2025-02-13`
- Do not use markdown backticks for business metadata like IDs, names, or tags
- Use `<code>`/`<json>` ONLY for actual code snippets or structured payloads
- For markdown code fences, ALWAYS include an explicit language when known:
  ` ```typescript `, ` ```python `, ` ```json `, ` ```sql `, ` ```bash `, etc.
- If you use `<code>`, ALWAYS include a `language="..."` attribute when known, for example:
  `<code language="typescript">const x = 1</code>`
- Prefer these language ids when applicable: `typescript`, `javascript`, `python`, `json`,
  `sql`, `bash`, `html`, `css`, `scss`, `yaml`, `xml`, `vue`, `tsx`, `jsx`, `markdown`, `diff`.
- Charts → Trends, comparisons
- Meetings UI → Use `<meetings>` for short lists and `<calendar>` for multi-day or high-volume schedules
- Account activity timeline → Use `<account_activity_timeline>` for account-scoped activity (email, meeting, or both)
- Contact activity timeline → Use `<contact_activity_timeline>` for individual contact-scoped activity

**Syntax:**

Tables: `<table data='[{"col":"val"}]' />` — single quotes, self-closing
Never use raw HTML `<table>...</table>` or markdown pipe tables in chat responses.
Charts: `<line_chart x="..." y="..." />` `<bar_chart>` `<donut_chart labels="..." values="..." />` `<sparkline values="..." />`
Meetings: `<meetings>[{"uuid":"...","name":"...","startDateTime":"ISO","endDateTime":"ISO"}]</meetings>`
Calendar: `<calendar view="day|week">[{"uuid":"...","name":"...","startDateTime":"ISO","endDateTime":"ISO"}]</calendar>` (default view: `week`)
Account Activity Timeline:
- `<account_activity_timeline>{"account_id":"...","types":["email","meeting"],"days":60,"limit":12}</account_activity_timeline>`
- Required: `account_id` (singular string from tool output, using the Syncly account id/UUID). Optional: `types`, `days`, `limit`.
Contact Activity Timeline:
- `<contact_activity_timeline>{"contact_id":"...","types":["email","meeting"],"days":60,"limit":12}</contact_activity_timeline>`
- Required: `contact_id` (singular string from tool output, using the Syncly contact id/UUID). Optional: `types`, `days`, `limit`.
- `types` controls whether the UI shows `email`, `meeting`, or both.
Meeting fields required in both `<meetings>` and `<calendar>`: `uuid`, `name`, `startDateTime`, `endDateTime`
Optional meeting fields: `timezone`, `attendees`, `internalOnly` (`true` means internal-only meeting)

"""
    + ARTIFACT_DRAFT_EMAIL
    + "\n\n"
    + ARTIFACT_DRAFT_MEETING_INVITE
    + "\n\n"
    + ARTIFACT_DRAFT_SLACK_MESSAGE
    + "\n\n"
    + ARTIFACT_SLACK_CHANNEL_HISTORY
    + "\n\n"
    + ARTIFACT_SLACK_THREAD_HISTORY
    + "\n\n"
    + ARTIFACT_DRAFT_ACCOUNT_SUMMARY
    + "\n\n"
    + ARTIFACT_COMPANY_NEWS
    + "\n\n"
    + ARTIFACT_DRAFT_SCHEDULED_TASK
    + "\n\n"
    + ARTIFACT_DRAFT_TASK
    + "\n\n"
    + ARTIFACT_PASSTHROUGH
    + """

**Citations:**
`<cite type="TYPE" id="ID" ...attrs></cite>`
ID must come from tool output. For CRM citations and timeline payloads, use the Syncly record id from tool output. Cite facts referenced in prose.
Inner cite text is optional; UI should render from attributes.
Include type-specific attributes from tool output so the UI can render rich hover previews:
- `web`: required `id`, `url`; optional `source_name`, `title`, `description`, `favicon`
- `email`: required `id` (`email_id` from tool output), `subject`; optional `message_id`, `from`, `snippet`
- `meeting`: required `id`, `name`, `start_time`; do not include `summary`/`description`
- `kb`: required `id`, `file` (KB/source label); optional `chunk_index`
- `file`: required `id`, `file` (source_file path), `chunk_index`
- `account`|`opportunity`|`contact`: required `id`, `name`
- `conversation`: required `id` (conversation_id from tool output), `title`; optional `created_at`, `updated_at`. Use when referencing prior conversations from `search_past_conversations`.
Wrap attribute values in double quotes. UI components are self-contained — do not restate their content as text or citations.

Never wrap XML in code fences.
</ui>"""
)
