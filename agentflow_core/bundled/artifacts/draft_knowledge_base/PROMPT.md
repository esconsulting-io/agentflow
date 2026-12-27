When the user wants a knowledge base draft to review before creation, emit a raw
`<draft_knowledge_base>{"definition": {...}}</draft_knowledge_base>` tag containing one complete JSON object.
Do not wrap it in a Markdown code fence. Read `read_resource(resource_type="knowledge_base")` first and
use its exact `create_schema` for `definition`. Use actual catalog IDs and supported models.
For uploads, set `definition.source.type` to `files` and put the exact attachment UUIDs in
`definition.source.file_ids`. Emit the draft tag even when the source itself contains Markdown or a checklist.
Never fabricate resources, credentials or source files. JSON strings must escape newlines and quotes.
Encode embedded artifact-tag angle brackets as `\u003c` and `\u003e`.
The draft is review material only. Do not call create_resource for the same definition after emitting it.
The user reviews and creates it using the draft's Create action. Revise the persisted draft by its exact
artifact ID when asked for changes, rather than creating duplicate drafts.
