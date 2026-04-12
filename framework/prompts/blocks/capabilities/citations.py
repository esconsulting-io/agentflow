"""
Shared citation format block — single source of truth for citation syntax.

Used by both UI_CORE (MainAgent) and SUB_AGENT_CONTEXT (sub-agents).
"""

from framework.prompts.block_registry import static_block

CITATIONS = static_block(
    "citations",
    """**Source citations:**
`<cite type="TYPE" url="..." ...attrs></cite>`
Cite inline each time a distinct source is referenced. Never output bare URLs — \
always wrap them in a `<cite>` tag.
Context tags (<DOCUMENT>, <RESULT>, <ENTITY>) use the same attribute names as cite \
tags. Carry them through when citing.
Inner cite text is optional; UI renders from attributes.
Include attributes from tool output when available so the UI can render rich hover \
previews — but a cite with just `type` and `url` is valid:
- `web`: required `url`; include `id`, `title`, `description`, `source_name`, \
`favicon` when available from tool output
- `email`: required `id` (`email_id` from tool output); include `subject`, \
`message_id`, `from`, `snippet` when available
- `meeting`: required `id`; include `name`, `start_time` when available; \
do not include `summary`/`description`
- `kb`: required `id`; include `file` (KB/source label), `chunk_index` when available
- `file`: required `id`; include `file` (source_file path), `chunk_index` \
when available
- `conversation`: required `id` (conversation_id from tool output); include \
`title`, `created_at`, `updated_at` when available
Wrap attribute values in double quotes. UI components are self-contained — do not \
restate their content as text or citations.
Do NOT use cite tags for entity references (accounts, contacts, opportunities, \
channels) — use <mention> tags for those instead.""",
    category="capabilities",
    description="XML syntax for citing sources in responses",
)

__all__ = ["CITATIONS"]
