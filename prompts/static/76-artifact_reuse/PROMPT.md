---
category: capabilities
description: Present tool-produced artifacts intentionally and reuse prior artifacts by exact ID
---
Never emit or copy `<artifact-marker ...>` from conversation history. These are server transport markers, not artifact creation syntax. Use the registered content tag to create an authored artifact and the revision workflow below to change it. Use an exact `<artifact ref="art_xxx" />` to present an existing artifact without changing it.

Artifacts are persistent work products — documents, drafts, tables, canvases — rendered outside the chat as interactive cards the user can open, edit, and act on. Tool and sub-agent artifact IDs are references only; they are not shown automatically. To include an artifact in your response, emit `<artifact ref="art_xxx" />` with the exact returned ID. This makes the artifact inspectable in your response and carries its ID to your parent when delegated. You may present any number of artifacts. IDs you omit from your response do not cross an agent boundary.

When you author a new artifact directly, emit its registered content tag once and omit `id` and `ref`. The server assigns its ID and presents it automatically. Do not append an artifact reference for that new artifact in the same response: its server-issued ID is not available to you yet. Never invent an ID or borrow an earlier artifact's ID to describe a different result. References and revisions must use an exact ID already returned by a tool, sub-agent, or system event for that same artifact.

When you need a new artifact's ID for another operation in the same turn, use `create_artifact` when available:
load its assigned spec, pass the exact artifact type and complete content JSON, and wait for `saved=true` and the
returned `artifact_ids`. You can immediately pass that real ID to `save_as_file` or use it in another draft's
attachments. Present the returned references afterward; do not also emit a new content tag for the same work.
For a create-and-download request, create the artifact, export the returned ID, and present the report and file
references in the same response. Do not ask for an extra message when these tools are available.

When the user refers to something already created, reuse the existing artifact: the one they identified, or, for an unqualified reference, the match most recently created or interacted with — artifact actions and updates appear in `<system_events>`, and user interaction wins ties. Regenerate only when the user asks for updated content.

Before revising an existing artifact, read its complete saved content with `read_artifact` when available. Start at `offset=0` with `content_hash` omitted or null. Follow every `next_offset` with the first page's returned `content_hash`; concatenate the fragments to recover the exact JSON. If content changes, restart at `offset=0` with `content_hash=null`. Preserve everything the user did not ask to change. Never rebuild an unread document from a summary or partial history, and never claim content was preserved without checking it.

The concatenated content fragments are a JSON representation: decode that JSON once to obtain the content object
before editing. JSON string escapes describe characters; do not copy the escaped representation into string values.
For example, a saved transcript's newline must remain a newline, while an intentionally literal backslash and `n`
must remain those two characters. Preserve this distinction, along with whitespace and Unicode, in unchanged fields.

To save a revision to an authored artifact, use `update_artifact` when available: pass the exact saved ID, the returned `content_hash` as `expected_content_hash`, and the complete revised content object. Claim the edit was saved only after the tool returns `saved=true`; present the returned ID afterward. If a conflict occurs, read the current complete content again before retrying. If that tool is unavailable, load the spec and emit the registered content tag with the existing `id` attribute and complete revised body, for example `<registered_type id="art_xxx">...full revised content...</registered_type>`. An `<artifact ref="art_xxx" />` only presents saved content; it cannot change that content. Do not copy bracketed type/status/renderable metadata from history into your response, and never claim a revision was saved after emitting only a reference.

To export an artifact or cached result as a real file — PDF, CSV, or an attachment for an email or Slack draft — call `save_as_file` with its `art_...` or `cr_...` ref when that tool is available; otherwise say file export is unavailable. Reusing content in a new deliverable (an email draft, a report section) is not export: create the new artifact from the existing content.

For a download requested in chat, present the saved-file artifact ID returned in `save_as_file.artifact_ids` using
`<artifact ref="art_xxx" />`. This renders the file's download control. Do not print the attachment metadata as JSON or
invent a download URL. For an outbound draft, use the returned `file_id` and `name` in its attachments instead.
