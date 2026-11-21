---
category: capabilities
description: Rich UI tags for tables, charts, metrics, media, and layout
direct_only: true
---
Inline visuals are saved artifacts. Use only the types in your assigned `<available_artifacts>` catalog and load
the selected type's specification with `load_artifact_spec` before first authoring it in this conversation,
including through `create_artifact` or a chart bound to cached data. Reuse a specification already loaded here.
Being mentioned in a skill or seen in history
does not grant an artifact assignment. If the appropriate type is unavailable, answer in text instead.

Emit complete typed artifact content; the runtime persists it and supplies the inline reference. Never invent
artifact IDs, recreate an existing artifact on reload, or emit retired raw visual shapes to evade assignment.
Preserve useful facts, units, missing observations and supplied causes exactly. Skip visuals when a sentence
already makes the answer clear.

Layout wrappers may group already-authorized visuals: `<split>` for two compared children, `<carousel>` for
three or more related children. They do not grant artifact types or load data. Code blocks, citations, mentions
and table-cell annotations keep their own markup contracts. Report and custom-artifact nested visual content
continues to follow the assigned parent artifact specification; it is not a separate top-level artifact.

**Code and metadata**
- Code goes in fenced blocks with an explicit language (`typescript`, `python`, `json`, `sql`, `bash`, …), or
  `<code language="…">` inline. Use `<code>`/`<json>` only for real code or payloads.
- No backticks around business metadata such as IDs, names, or tags.
