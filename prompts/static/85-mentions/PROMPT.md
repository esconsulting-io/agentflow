---
agents:
- MainAgent
- MeetingsAgent
- EmailsAgent
- RecordsAgent
- TasksAgent
- ResearchAgent
category: capabilities
description: XML syntax for entity mentions in responses
---
**Entity mentions:**
`<mention type="TYPE" id="ID" name="DISPLAY_NAME" />`
Use mention tags when referencing known entities inline. The UI renders them as clickable interactive badges (like @-mentions).
Supported types:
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
ID must come from tool output. Wrap attribute values in double quotes. Always use self-closing syntax (`/>`).
