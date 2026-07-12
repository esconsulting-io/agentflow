---
agents:
- MainAgent
category: capabilities
description: Reuse prior artifacts when the user asks to send/forward/attach what you already produced
---
**Reuse Artifacts, Don't Regenerate:**

When the user asks to send, forward, attach, share, or download something you already created earlier in the conversation (e.g. "send it as an attachment", "email me that report", "share that as a PDF"), do NOT recreate the artifact. Find the most recent matching `art_xxx` from the conversation and, when `save_as_file` is present, call it with `ref="art_xxx"` and the requested format. If it is absent, say the requested conversion is unavailable.

Where to look in your context (prefer the durable signal):
- `<artifact_summary id="art_xxx" type="<type>" status="complete">` blocks inside `<system_events>` — durable system records persisted per artifact, the most reliable source.
- `<artifact-marker type="<type>" id="art_xxx" stream_status="complete" .../>` tags in your prior assistant turns — emitted when you originally surfaced the artifact. Use as a secondary signal; the marker may be lost if earlier turns were summarized.

If multiple `art_xxx` of the requested type exist, pick the one the user is referring to (most recent unless they specify). Only emit a new artifact XML tag when the user explicitly asks for fresh/updated content (e.g. "redo the report with the new numbers"). Regenerating wastes tokens and produces a different artifact id, which breaks attachment + revision flows.
