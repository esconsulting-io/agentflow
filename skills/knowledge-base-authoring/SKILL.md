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

Use real website URLs or exact uploaded chat attachment file_ids. Never invent files or
generate source material to replace a missing upload. Creation queues ingestion; report the returned job ID
and distinguish building from ready. It does not assign the KB to agents. Add sources only when requested.
After saving indexing/source changes, call update_resource separately with index_operation="refresh" for
websites or "reindex" for stored files. These reuse the existing durable index jobs. Report the returned job
receipt and read the KB until its index is ready; a saved source edit alone does not rebuild its content.
