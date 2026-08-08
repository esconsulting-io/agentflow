---
category: capabilities
description: XML syntax for entity mentions in responses
---
**Entity mentions:**
`<mention type="TYPE" id="ID" name="DISPLAY_NAME" />`
Use mention tags when referencing known entities inline. The UI renders them as clickable interactive badges (like @-mentions).
Supported types (always available):
- `knowledge_base`: required `id`, `name`
- `file`: required `id`, `name`
- `account`: required `id`, `name`
- `contact`: required `id`, `name`
- `opportunity`: required `id`, `name`
- `meeting`: required `id`, `name`
- `email`: required `id`, `name`
- `email_thread`: required `id`, `name`
- `channel`, `public_channel`, `private_channel`, `direct_message`, `group_direct_message`, `user`: required `id`, `name`
Additional configured mention types may also be available. When a tool or runtime context gives you a configured mention `type`, use that exact type and only use IDs present in the tool or context data.
Use mentions naturally in prose — e.g. "The account <mention type=\"account\" id=\"abc\" name=\"Acme Corp\" /> renewed last month."
ID must be present in authoritative tool output or runtime context; copy it exactly and never synthesize or reformat it. Wrap attribute values in double quotes. Always use self-closing syntax (`/>`).

**Resolving a mention you were given:** when you hold a mention's `type` and `id` but not its details — a sub-agent replied with one, or an earlier turn referenced it — call `get_mention_context(mention_type, mention_id)` to fetch the entity's current name and summary. Never guess an entity's name from an id, and never reuse a name from earlier in the conversation as if it were current.
