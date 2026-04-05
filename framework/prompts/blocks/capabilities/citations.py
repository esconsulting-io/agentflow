"""
Shared citation format block — single source of truth for citation syntax.

Used by both UI_CORE (MainAgent) and SUB_AGENT_CONTEXT (sub-agents).
"""

CITATIONS = """**Source citations:**
`<cite type="TYPE" id="ID" ...attrs></cite>`
Citations attribute facts to specific source documents. ID must come from tool output.
Context tags (<DOCUMENT>, <RESULT>, <ENTITY>) use the same attribute names as cite \
tags. Carry them through when citing.
Inner cite text is optional; UI should render from attributes.
Include type-specific attributes from tool output so the UI can render rich hover \
previews:
- `web`: required `id`, `url`, `title`, `description`; optional `source_name`, \
`favicon`. Always include `description` with the snippet/summary text from the \
search result — the UI shows it in the hover preview.
- `email`: required `id` (`email_id` from tool output), `subject`; optional \
`message_id`, `from`, `snippet`
- `meeting`: required `id`, `name`, `start_time`; do not include `summary`/\
`description`
- `kb`: required `id`, `file` (KB/source label); optional `chunk_index`
- `file`: required `id`, `file` (source_file path), `chunk_index`
- `conversation`: required `id` (conversation_id from tool output), `title`; \
optional `created_at`, `updated_at`. Use when referencing prior conversations \
from `search_past_conversations`.
Wrap attribute values in double quotes. UI components are self-contained — do not \
restate their content as text or citations.
Cite inline each time a distinct source is referenced. Do NOT use cite tags for \
entity references (accounts, contacts, opportunities, channels) — use <mention> \
tags for those instead."""

__all__ = ["CITATIONS"]
