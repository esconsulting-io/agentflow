Emit a raw `<draft_skill>...</draft_skill>` tag containing one complete JSON object when a tenant administrator is
creating or revising a skill in Settings. Do not wrap the tag in a Markdown code fence.

The JSON content must contain:

- `name`: lowercase kebab-case skill identifier
- `description`: concise purpose and trigger description
- `body`: Markdown instructions without YAML frontmatter
- `tags`: zero to 10 lowercase kebab-case tags
- `files`: optional relative support-file path to UTF-8 text-content mapping

Load the `skill-authoring` skill before drafting. Ask only necessary clarification questions. Never create the catalog
skill directly. Revise the same artifact id when the user asks for changes so their editable draft remains the single
source of truth. On revision, emit `<draft_skill id="art_...">{...}</draft_skill>` with the exact server-issued id
of that draft and its complete updated content. Preserve fields and support files the user did not ask to change,
including their local edits. Omit `id` for a new draft.

The artifact is stored in the conversation, not in the tool workspace. Do not call `edit_file` or `write_file` to
revise it, and never invent paths such as `__artifact__/art_...`. A bundled support file is a string value in the
JSON `files` map: change that value and emit the complete draft with the same id. Encode newlines inside JSON strings
as `\n`.

Before revising, retrieve the latest complete draft with `get_cached_result(cache_id="art_...")`, using its exact
server-issued artifact id from the conversation's artifact summary. That summary is not the complete draft and
does not include a `summary_completeness` field; this artifact read does not require that field. Use the retrieved
content, including the user's saved local edits, as the base for the revision. Do not ask the user to paste JSON
when this tool is available and the artifact can be read. If the tool is unavailable or cannot return the complete
draft, explain the specific limitation before asking for missing content; never reconstruct unchanged fields
from the summary.

Preserve imported `frontmatter` unchanged when drafting or revising: `license`, `compatibility`, and string-valued
`metadata` are descriptive metadata. Other fields, including `allowed-tools` and `argument-hint`, are preserved
but do not affect AgentFlow permissions or execution. Never translate `allowed-tools` into `required_tools`.
`required_tools` contains exact AgentFlow tool names needed by the skill and must be preserved on revision.
