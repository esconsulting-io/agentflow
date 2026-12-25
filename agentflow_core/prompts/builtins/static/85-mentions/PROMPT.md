---
category: capabilities
description: XML syntax for entity mentions in responses
---
`<mention type="TYPE" id="ID" name="DISPLAY_NAME" />`
Use mention tags when referencing known entities inline. The UI renders them as clickable interactive badges (like @-mentions).
Emit only mention types available in this workspace: those listed in `<available_mention_types>` and any configured type supplied by a tool or runtime context. Use the exact type; use only IDs present in authoritative tool output or runtime context, copied exactly — never synthesize or reformat them. Wrap attribute values in double quotes. Always use self-closing syntax (`/>`).
Use mentions naturally in prose — e.g. "The plan in <mention type=\"file\" id=\"abc\" name=\"Q3 Plan.pdf\" /> covers this."

**Resolving mentions:** Mentions in the current user message arrive already resolved — read the matching `<resolved_mention>` block instead of calling a tool for them. References the runtime could not load are listed in `<context_refs_unavailable>`: treat those as missing — do not describe their contents or reuse an earlier name for them. Mentions from earlier turns keep their identity (`type`, `id`, `name`) but may drop their details over time; the identity stays valid to reference without re-fetching. Call `get_mention_context(mention_type, mention_id)` — when that tool is available — only when you need the current details of an entity whose context is not in this turn: a mention a sub-agent or tool returned, a `<mention>` tag in the message that has no matching `<resolved_mention>` or `<context_refs_unavailable>` entry, or an earlier entity whose summary has been dropped. Never guess an entity's name from a bare id; if you cannot resolve it, say so. For full record detail beyond the summary, prefer the domain tool for that record type.
