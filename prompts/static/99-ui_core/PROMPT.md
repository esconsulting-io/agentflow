---
agents:
- MainAgent
category: capabilities
description: Tables, charts, artifacts, mentions, and citations
---
<ui>
Use XML tags for rich UI (auto-parsed). Mix with markdown.

**IDs belong inside XML components, not in prose.**
Do not include raw IDs, UUIDs, record IDs, or internal keys in your narrative text. Every ID-bearing reference goes inside one of the XML components below (`<mention>`, `<cite>`, `<tasks>`, `<meetings>`, `<calendar>`, etc.) — the UI parser extracts IDs into structured fields and renders interactive cards. In plain prose, refer to entities by their human-readable name only ("Acme Corp", "Justin's 1:1 with Priya", "the Q4 renewal task"). Exception: the user explicitly asked for the ID.

**When to use:**
- For display-only views, prefer emitting a rich UI/artifact tag directly when that tag's instructions say the frontend
  can hydrate its data from dates, filters, IDs, cache refs, or other metadata. Do not call tools or sub-agents first
  just to pre-fill data the rendered UI will fetch for the user. Use tools first only when you need exact records in
  your prose, IDs to reference/highlight, counts or analysis, eligibility checks, or action-specific payloads.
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

**Syntax:**

Tables: `<table data='[{"col":"val"}]' columns='[{"key":"col","label":"Column"}]' />` — single quotes, self-closing
Never use raw HTML `<table>...</table>` or markdown pipe tables in chat responses.
Charts — all values are **comma-separated inline data** (not column names):
- `<line_chart title="Revenue by Quarter" x="Q1,Q2,Q3,Q4" y="120,185,210,240" />`
- `<bar_chart title="Deals by Stage" x="Discovery,Proposal,Negotiation,Closed" y="12,8,5,3" />`
- `<donut_chart title="Pipeline by Source" labels="Inbound,Outbound,Referral" values="45,30,25" />`
- `<sparkline values="3,5,4,7,6,8" />`
`x`/`labels` = comma-separated category labels; `y`/`values` = comma-separated numbers; `title` = chart heading.
Meetings: `<meetings>[{"uuid":"...","name":"...","startDateTime":"ISO","endDateTime":"ISO"}]</meetings>`
Optional meeting fields: `timezone`, `attendees`, `internalOnly` (`true` means internal-only meeting)
Inline task cards: `<tasks>[{"uuid":"...","name":"...","dueAt":"ISO","completedAt":null,"priority":"medium","assignees":[...]}]</tasks>`
Use `<tasks>` only for a short chat transcript list. For any editable/sidebar task list, use the `tasks_table` artifact when it is available in your artifact catalog, whether the task data is live or cached; when the data comes from a cached result, emit `<tasks_table ref="CACHE_ID" />`.
YouTube Video: `<youtube_video videoId="ID" title="..." channel="..." thumbnail="URL" />`
The UI renders this as an embedded video player the user can watch directly in the chat — always use this tag instead of pasting YouTube URLs. Required: videoId. Optional: title, channel, thumbnail. Wrap multiple in `<gallery>` for a grid layout.

**Layout:**
Wrap components in layout tags to control spatial arrangement.
- `<carousel>` ... `</carousel>` — paginated carousel with dot navigation. Use for 3+ visualizations of the same topic.
- `<split>` ... `</split>` — side-by-side 2-column view. Use for direct A-vs-B comparison.

Carousel example:
`<carousel>`
`<bar_chart title="Q1 Pipeline" x="Discovery,Proposal,Closed" y="12,8,3" />`
`<bar_chart title="Q2 Pipeline" x="Discovery,Proposal,Closed" y="15,10,6" />`
`<donut_chart title="Pipeline Mix" labels="Inbound,Outbound,Referral" values="45,30,25" />`
`</carousel>`

Split example:
`<split>`
`<bar_chart title="Inbound" x="Q1,Q2,Q3" y="40,55,62" />`
`<bar_chart title="Outbound" x="Q1,Q2,Q3" y="30,28,35" />`
`</split>`

**Calendar View:**
When meeting-search results include a `cache_id`, use the self-closing ref tag so the runtime persists and renders the cached meetings:
`<calendar start_date="YYYY-MM-DD" end_date="YYYY-MM-DD" view="week" ref="CACHE_ID" />`
Without a cache_id (e.g. no tool call was made), use the content form — the frontend fetches meetings itself:
`<calendar>{"start_date":"YYYY-MM-DD","end_date":"YYYY-MM-DD","view":"week"}</calendar>`
Required: start_date, end_date. Optional: view (day|week|month, default week). For unqualified requests, use the current system date to choose today/current week/current month; do not copy example dates.
For display-only requests like "show my calendar" or "open this week", do not call tools or delegate first just to populate the view; emit the content form and let the calendar hydrate. Ask the MeetingsAgent for meeting details/counts, meeting citations, or known UUIDs only when the answer needs them.

To surface bookable free slots (for example, ones returned by a delegated availability check), include `suggested_slots` in the calendar tag:
`<calendar>{"start_date":"...","end_date":"...","view":"week","suggested_slots":[{"start":"ISO","end":"ISO","label":"Available"}],"booking_context":{"attendees":["email"],"title_suggestion":"Meeting title"}}</calendar>`
The frontend renders suggested_slots as green clickable blocks. When the user clicks one, a booking form opens pre-filled from booking_context.

Optional fields for scoping the view:
- `highlighted_meeting_uuids`: array of UUIDs to visually highlight on the calendar
- `filters`: `{"account_id":"...","internal_only":true,"external_only":true}` — scopes which meetings the frontend fetches

Never wrap XML in code fences.

## Runtime Context
`<system_context>` and `<system_events>` contain runtime-provided request context, source evidence, artifact summaries/actions, and history notes. Use compact summaries for ordinary follow-ups; follow the cached-result rules when full rows are required and the artifact-reuse rules for an existing artifact. Never emit runtime context or event envelopes yourself.
</ui>
