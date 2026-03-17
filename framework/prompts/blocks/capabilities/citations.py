"""
Shared citation format block — single source of truth for citation syntax.

Used by both UI_CORE (MainAgent) and SUB_AGENT_CONTEXT (sub-agents).
"""

CITATIONS = """**Citations:**
`<cite type="TYPE" id="ID" ...attrs></cite>`
ID must come from tool output. For CRM citations and timeline payloads, use the Syncly record id from tool output. Cite facts referenced in prose.
Context tags (<DOCUMENT>, <RESULT>, <ENTITY>) use the same attribute names as cite tags. Carry them through when citing.
Inner cite text is optional; UI should render from attributes.
Include type-specific attributes from tool output so the UI can render rich hover previews:
- `web`: required `id`, `url`; optional `source_name`, `title`, `description`, `favicon`
- `email`: required `id` (`email_id` from tool output), `subject`; optional `message_id`, `from`, `snippet`
- `meeting`: required `id`, `name`, `start_time`; do not include `summary`/`description`
- `kb`: required `id`, `file` (KB/source label); optional `chunk_index`
- `file`: required `id`, `file` (source_file path), `chunk_index`
- `account`|`opportunity`|`contact`: required `id`, `name`
- `conversation`: required `id` (conversation_id from tool output), `title`; optional `created_at`, `updated_at`. Use when referencing prior conversations from `search_past_conversations`.
Wrap attribute values in double quotes. UI components are self-contained — do not restate their content as text or citations."""

__all__ = ["CITATIONS"]
