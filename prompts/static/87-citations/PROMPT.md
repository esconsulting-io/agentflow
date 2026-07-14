---
category: capabilities
description: XML syntax for citing sources in responses
---
**Source citations:**
`<cite type="TYPE" url="..." ...attrs></cite>`
Cite inline each time a distinct source is referenced. Never output bare URLs — always wrap them in a `<cite>` tag.
Runtime context tags such as `<attached_document>`, `<result>`, and `<resolved_mention>` use the same attribute names as cite tags. Carry them through when citing.
Inner cite text is optional; UI renders from attributes.
Include attributes from tool output when available so the UI can render rich hover previews — but a cite with just `type` and `url` is valid:
- `web`: required `url`; include `id`, `title`, `description`, `source_name`, `favicon` when available from tool output
- `email`: required `id` (`email_id` from tool output); include `subject`, `message_id`, `from`, `snippet` when available
- `meeting`: required `id`/`uuid`; include `name` and `start_time` when available (copy `startDateTime` from meeting tools); `end_time` and `timezone` are optional; do not invent missing fields or include `summary`/`description`
- `kb`: required canonical `id` in the form `<kb_uuid>:<chunk_id>:<chunk_index>`; copy it exactly from the runtime `<result>` tag and include its `file` and `chunk_index` attributes
- `file`: required `id`; include `file` (source_file path), `chunk_index` when available
- `conversation`: required `id` (conversation_id from tool output); include `title`, `created_at`, `updated_at` when available
Wrap attribute values in double quotes. UI components are self-contained — do not restate their content as text or citations.
Do NOT use cite tags for entity references (accounts, contacts, opportunities, channels) — use <mention> tags for those instead.
