"""
UI prompt block - UI components and artifacts.

UI_CORE contains the universally needed rendering instructions (tables, charts,
meetings, activity timelines, code formatting, citations).  Individual artifact
constants are exported separately so sub-agents can include only their
domain-specific blocks.

The legacy ``UI`` constant concatenates everything for backward compatibility
but should not be used in new block registrations — prefer ``ui_core`` plus
only the artifact blocks the agent actually needs.
"""

from framework.prompts.blocks.capabilities.citations import CITATIONS
from framework.prompts.blocks.capabilities.mentions import MENTIONS

# ---------------------------------------------------------------------------
# Artifact sub-blocks (importable by sub-agents)
# ---------------------------------------------------------------------------

ARTIFACT_DRAFT_EMAIL = """**Email Draft:**
`<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
Required: to, subject, body. Optional: cc, bcc, attachments, thread_id, in_reply_to, references.
For replies in an existing thread, include threading fields so the draft lands in the correct thread:
- `<thread_id>provider thread ID</thread_id>` (e.g. Gmail threadId from email_threads or get_email)
- `<in_reply_to>Message-ID of the email being replied to</in_reply_to>` (messageId from get_email)
- `<references>space-separated Message-IDs</references>` (from email headers)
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
`<slack_channel_history ref="CACHE_ID" />` — use this after fetching channel history. When the tool result includes a `cache_id`, emit the self-closing ref tag. The system resolves the full payload automatically.
For small uncached results, wrap the full JSON payload: `<slack_channel_history>{...}</slack_channel_history>`
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_SLACK_THREAD_HISTORY = """**Slack Thread History:**
`<slack_thread_history ref="CACHE_ID" />` — use this after fetching thread replies. When the tool result includes a `cache_id`, emit the self-closing ref tag. The system resolves the full payload automatically.
For small uncached results, wrap the full JSON payload: `<slack_thread_history>{...}</slack_thread_history>`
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


ARTIFACT_CALENDAR = """**Calendar View:**
When search_meetings results include a `cache_id`, use the self-closing ref tag so the frontend renders the cached meetings instantly:
`<calendar start_date="2026-03-15" end_date="2026-03-21" view="week" ref="CACHE_ID" />`
Without a cache_id (e.g. no tool call was made), use the content form — the frontend fetches meetings itself:
`<calendar>{"start_date":"2026-03-15","end_date":"2026-03-21","view":"week"}</calendar>`
Required: start_date, end_date. Optional: view (day|week|month, default week).

When the user asks about availability or scheduling, call `check_availability` first, then emit `<calendar>` with the free slots:
`<calendar>{"start_date":"...","end_date":"...","view":"week","suggested_slots":[{"start":"ISO","end":"ISO","label":"Available"}],"booking_context":{"attendees":["email"],"title_suggestion":"Meeting title"}}</calendar>`
The frontend renders suggested_slots as green clickable blocks. When the user clicks one, a booking form opens pre-filled from booking_context.

Optional fields for scoping the view:
- `highlighted_meeting_uuids`: array of UUIDs to visually highlight on the calendar
- `filters`: `{"account_id":"...","internal_only":true,"external_only":true}` — scopes which meetings the frontend fetches"""

ARTIFACT_COMPANY_NEWS = """**Company News:**
`<company_news>{"account_id":"001xxx"}</company_news>`
Required: account_id. The frontend automatically fetches and renders the news digest with source links.
Do NOT include summary, sources, or any other data — only account_id.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_ACCOUNT_SUMMARY = """**Account Summary:**
`<account_summary>{"account_id":"001xxx"}</account_summary>`
Required: account_id. The frontend automatically fetches and renders the full summary text, recommendations, and Save-as-Task buttons.
Do NOT call the `account_summary` tool or generate content yourself — only emit the tag with account_id.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_ACCOUNT_RECOMMENDATIONS = """**Account Recommendations:**
`<account_recommendations>{"account_id":"001xxx"}</account_recommendations>`
Required: account_id. The frontend automatically fetches and renders recommendation cards with Save-as-Task buttons.
Do NOT generate recommendations yourself — only emit the tag with account_id.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_ACCOUNT_HEALTH = """**Account Health:**
`<account_health>{"account_id":"001xxx"}</account_health>`
Required: account_id. The frontend automatically fetches and renders the health assessment card with risk level, signals, and risk factors.
Do NOT generate health data yourself — only emit the tag with account_id.
To revise: add `id="art_xxx"` attribute."""

ARTIFACT_RECORDS_TABLE = """**Records Table:**
`<records_table>{"object_type": "accounts", "view_id": "uuid"}</records_table>`
Required: `object_type` (`"accounts"`, `"opportunities"`, or `"contacts"`).
Optional: `view_id` (UUID of a saved view — call `list_views` first to discover available views).
The frontend renders the full interactive records table and fetches all data itself — do NOT call record lookup tools before emitting this artifact.
When the user asks to see records, a named view, or browse a table:
1. Call `list_views(object_type=...)` to discover saved views and their UUIDs.
2. Pick the best matching view (or omit `view_id` for the default view).
3. Emit the `<records_table>` artifact with the chosen `view_id`.
IMPORTANT: Do NOT display the `list_views` result as a `<table>` or any other UI component. The views data is for your decision-making only — use it to select the right `view_id`, then emit `<records_table>`.
Do not emit for single-record lookups or questions answerable in text — delegate to RecordsAgent for those."""

ARTIFACT_PASSTHROUGH = """**Artifact Passthrough:**
When a sub-agent tool result contains an artifact marker like
`[artifact:type:id:stream_status:has_renderable_payload:renderable_unit_count:renderable_unit_type]`,
include it verbatim in your response where the artifact should appear. Do not regenerate the artifact XML — the artifact already exists. Add natural language context around it."""

# ---------------------------------------------------------------------------
# UI_CORE — universally needed rendering instructions (tables, charts,
# meetings, activity timelines, code formatting, citations).
# Does NOT include domain-specific artifact blocks.
# ---------------------------------------------------------------------------

UI_CORE = (
    """<ui>
Use XML tags for rich UI (auto-parsed). Mix with markdown.

**When to use:**
- Tables → ONLY for 5+ rows of structured data. For 1-4 records, NEVER use a table.
  Instead use bullets or a cite tag + accompanying list, for example:
  `<mention type="account" id="f6cd7aa1-301f-49fb-b8f4-021c8afa8ed5" name="Adams Group" />` — Account snapshot
  `- **Owner:** Justin Swansburg`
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
- Meetings UI → Use `<meetings>` for short lists and `<calendar>` for multi-day schedule views or availability
- Account activity timeline → Use `<account_activity_timeline>` for account-scoped activity (email, meeting, or both)
- Contact activity timeline → Use `<contact_activity_timeline>` for individual contact-scoped activity

**Syntax:**

Tables: `<table data='[{"col":"val"}]' />` — single quotes, self-closing
Never use raw HTML `<table>...</table>` or markdown pipe tables in chat responses.
Charts — all values are **comma-separated inline data** (not column names):
- `<line_chart title="Revenue by Quarter" x="Q1,Q2,Q3,Q4" y="120,185,210,240" />`
- `<bar_chart title="Deals by Stage" x="Discovery,Proposal,Negotiation,Closed" y="12,8,5,3" />`
- `<donut_chart title="Pipeline by Source" labels="Inbound,Outbound,Referral" values="45,30,25" />`
- `<sparkline values="3,5,4,7,6,8" />`
`x`/`labels` = comma-separated category labels; `y`/`values` = comma-separated numbers; `title` = chart heading.
Meetings: `<meetings>[{"uuid":"...","name":"...","startDateTime":"ISO","endDateTime":"ISO"}]</meetings>`
Calendar: `<calendar start_date="..." end_date="..." view="week" ref="CACHE_ID" />` when search results have a cache_id; otherwise `<calendar>{"start_date":"...","end_date":"...","view":"week"}</calendar>`
Account Activity Timeline:
- `<account_activity_timeline>{"account_id":"...","types":["email","meeting"],"days":60,"limit":12}</account_activity_timeline>`
- Required: `account_id` (singular string from tool output, using the Syncly account id/UUID). Optional: `types`, `days`, `limit`.
Contact Activity Timeline:
- `<contact_activity_timeline>{"contact_id":"...","types":["email","meeting"],"days":60,"limit":12}</contact_activity_timeline>`
- Required: `contact_id` (singular string from tool output, using the Syncly contact id/UUID). Optional: `types`, `days`, `limit`.
- `types` controls whether the UI shows `email`, `meeting`, or both.
Meeting fields required in `<meetings>`: `uuid`, `name`, `startDateTime`, `endDateTime`
Optional meeting fields in `<meetings>`: `timezone`, `attendees`, `internalOnly` (`true` means internal-only meeting)

"""
    + ARTIFACT_CALENDAR
    + "\n\n"
    + ARTIFACT_DRAFT_SCHEDULED_TASK
    + "\n\n"
    + ARTIFACT_DRAFT_TASK
    + "\n\n"
    + ARTIFACT_PASSTHROUGH
    + "\n\n"
    + MENTIONS
    + "\n"
    + CITATIONS
    + """

Never wrap XML in code fences.

## Runtime Context
The runtime inserts `<system_context>` blocks into a subsequent user message in the conversation at three points:

1. After you render an artifact, a brief summary describes what was shown.
   The user sees the full interactive artifact; you receive a compact summary.
   Use it to answer follow-up questions without making additional tool calls.

2. When the user interacts with an artifact (sends an email, schedules a
   meeting, creates a task, etc.), a notification describes the action and current state.

3. When conversation history is compacted, a note appears after the summary
   confirming what was summarized. Use `search_past_conversations` if you
   need specific details the summary does not cover.

Guidance:
- For display-only requests: emit the artifact + a brief response.
- For analytical follow-ups: reason over the summary without extra tool calls.
- For deep analysis beyond what the summary provides: call `get_artifact_content`
  with the artifact ID included in the summary.
- Do not emit `<system_context>`, `<artifact_summary>`, or `<artifact_action>` tags.
  These are runtime-provided only.
</ui>"""
)

# Legacy alias — UI_CORE is the canonical block. All new registrations should
# use "ui_core". This alias exists only so old imports don't break at runtime.
UI = UI_CORE
