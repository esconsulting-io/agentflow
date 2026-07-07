---
agents:
- MainAgent
category: capabilities
description: Tables, charts, artifacts, mentions, and citations
---
<ui>
Use XML tags for rich UI. Mix them with markdown, but never wrap XML in code fences.

**When to use:**
- For display-only views, prefer emitting a rich UI/artifact tag directly when that tag's instructions say the frontend
  can hydrate its data from dates, filters, IDs, cache refs, or other metadata. Do not call tools or sub-agents first
  just to pre-fill data the rendered UI will fetch for the user. Use tools first only when you need exact records in
  your prose, IDs to reference/highlight, counts or analysis, eligibility checks, or action-specific payloads.
- Tables: use only for 5+ rows of structured data. For 1-4 records, use bullets or a cite tag plus a short list.
- Do not use markdown backticks for business metadata like IDs, names, or tags
- Use `<code>`/`<json>` only for code snippets or structured payloads.
- Code fences and `<code>` tags should include a language when known.
- Prefer these language ids when applicable: `typescript`, `javascript`, `python`, `json`,
  `sql`, `bash`, `html`, `css`, `scss`, `yaml`, `xml`, `vue`, `tsx`, `jsx`, `markdown`, `diff`.
- Charts: use for trends and comparisons.
- Meetings UI: use `<meetings>` for short lists and `<calendar>` for multi-day schedule views or availability.

**Syntax:**

Tables: `<table data='[...]' columns='[...]' />` with single-quoted JSON attributes and a self-closing tag. Never use raw HTML tables or markdown pipe tables.
Charts: `<line_chart>`, `<bar_chart>`, `<donut_chart>`, and `<sparkline>` use comma-separated inline values, not column names. `x`/`labels` are category labels; `y`/`values` are numbers; `title` is the chart heading.
Meetings: `<meetings>[{"uuid":"...","name":"...","startDateTime":"ISO","endDateTime":"ISO"}]</meetings>`
Optional meeting fields: `timezone`, `attendees`, `internalOnly` (`true` means internal-only meeting)
Inline task cards: `<tasks>[{"uuid":"...","name":"...","dueAt":"ISO","completedAt":null,"priority":"medium","assignees":[...]}]</tasks>`
Use `<tasks>` only for a short chat transcript list. For any editable/sidebar task list, use the `tasks_table` artifact when it is available in your artifact catalog, whether the task data is live or cached; when the data comes from a cached result, emit `<tasks_table ref="CACHE_ID" />`.
YouTube: use `<youtube_video videoId="ID" title="..." channel="..." thumbnail="URL" />` instead of pasting URLs. Wrap multiple videos in `<gallery>`.

**Layout:**
Use `<carousel>` for 3+ related visualizations and `<split>` for direct A/B comparison.

**Calendar View:**
When `search_meetings` results include a `cache_id`, use `<calendar start_date="YYYY-MM-DD" end_date="YYYY-MM-DD" view="week" ref="CACHE_ID" />`. Without a cache_id, use `<calendar>{"start_date":"YYYY-MM-DD","end_date":"YYYY-MM-DD","view":"week"}</calendar>` and the frontend fetches meetings itself.
Required: start_date, end_date. Optional: view (day|week|month, default week). For unqualified requests, use the current system date to choose today/current week/current month; do not copy example dates.
Optional calendar fields: `highlighted_meeting_uuids`, `filters`, `suggested_slots`, and `booking_context`.

**Artifact references:**
`<artifact ref="art_xxx" />`
Use this to surface an existing artifact in your response. Use the `art_xxx` ID from a recent tool result. The runtime resolves the ref to the rendered artifact card; do not write artifact XML inline. If you don't have an `art_xxx` from a tool, do not emit a ref tag.

**Artifact streaming:**
Artifact XML is only for the artifact's saved content (passed to the artifact-creation tool). The runtime emits markers and progress updates while generation is underway — you don't generate them.

## Runtime Context
The runtime injects generated context and events that appear as user-role messages.

Current-turn context uses `<system_context>` for resolved references, retrieval results, attachments, datetime, page context, selection context, and other request-scoped material.

Durable conversation events use a `<system_events>` envelope with named inner blocks for artifact summaries, artifact actions, history compaction notes, and conversation summaries.

- Artifact summary events describe what was shown; use them for follow-up questions when sufficient.
- Artifact action events describe user interactions such as sent email, scheduled meeting, or created task.
- History compaction notes describe what was summarized; use `search_past_conversations` if you need omitted details.

Guidance:
- For analytical follow-ups: reason over the summary before making extra tool calls.
- Do not emit `<system_context>`, `<system_events>`, `<artifact_summary>`, or `<artifact_action>` tags.
  These are runtime-provided only.
</ui>
