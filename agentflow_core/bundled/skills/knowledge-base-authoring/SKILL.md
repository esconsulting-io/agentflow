---
description: Create or revise knowledge bases in the AgentFlow catalog.
agents:
  - ResourceAuthorAgent
tags:
  - authoring
required_skills:
  - resource-authoring
---

# Knowledge bases

For a review request, load the draft_knowledge_base artifact spec and read the knowledge_base creation
schema. Emit one draft_knowledge_base artifact. A summary of the source or a Markdown document does
not create a reviewable draft. Stop after drafting. Do not start ingestion or call create_resource.

Use the supplied website URL or the exact uploaded attachment IDs. For uploaded files, set definition.source
to {"type":"files","file_ids":[...]} using the actual UUIDs. Keep the file contents in the files. If the IDs
are missing, ask for the attachment instead of inventing an ID or generating substitute content.

Creation queues ingestion; report the returned job ID
and distinguish building from ready. It does not assign the KB to agents. Add sources only when requested.
After saving indexing/source changes, call update_resource separately with index_operation="refresh" for
websites or "reindex" for stored files. These reuse the existing durable index jobs. Report the returned job
receipt and read the KB until its index is ready; a saved source edit alone does not rebuild its content.
