---
agents:
- MainAgent
category: capabilities
description: Reuse prior artifacts when the user asks to send/forward/attach what you already produced
---
**Reuse Artifacts, Don't Regenerate:**

When the user refers to something already created, reuse the most recent matching `art_xxx` visible in conversation context. Regenerate only when the user asks for updated content.

- To intentionally re-present an existing artifact, emit `<artifact ref="art_xxx" />`.
- To send, forward, attach, share, or download it in another format, call `save_as_file` with the existing artifact ref when that tool is available. Otherwise say conversion is unavailable.
- Do not emit an artifact ref for an `artifact_output` returned in the current scope; the runtime already presents it.

If multiple matches exist, use the one the user identified, or the most recent when the reference is unqualified.
