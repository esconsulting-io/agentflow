# Target Postgres Schema (post-squash)

This document defines the **intended baseline schema** after we squash/reset Alembic migrations.

Principles applied:
- **DB-per-tenant**: do not store `tenant_id` inside tenant databases.
- **No duplicate sources of truth**: remove redundant columns once a normalized table exists.
- **Only keep what the code uses** (or what is required to preserve current functionality).

## Keep (tables)

We keep all currently-used tables:
- `agents`
- `agent_subagents`
- `tools`
- `agent_tools`
- `conversations`
- `conversation_parts`
- `attachments`
- `artifacts` (explicitly created in baseline — currently missing from migration chain)
- `execution_metrics`
- `user_settings`
- `prompt_configurations`
- `llm_configurations`
- `knowledge_bases`
- `kb_documents`
- `agent_kbs`

## Simplify (table/column changes)

### 1) Drop `agents.knowledge_bases`
- **Why**: duplicates the normalized `agent_kbs` junction table (the code already treats `agent_kbs` as source of truth for retrieval selection / UI responses).\n+- **Required code updates**: stop persisting/reading `knowledge_bases` on `agents`; rely on `agent_kbs` for assignments.

### 2) Drop `batch_jobs` + `batch_job_items` tables
- **Why**: unused end-to-end; no frontend calls the batch endpoints. Endpoint code retained for future use.

### 3) Drop `enrichment_cache` table
- **Why**: the entire enrichment caching layer is dead code. `_apply_enrichment()` is defined but never called.

### 4) Drop `agents.planning_config`, `agents.reflection_config`, `agents.retrieval_config`
- **Why**: written to DB but never read at runtime. The agent only uses boolean flags (`enable_planning`, `enable_reflection`, `enable_retrieval`). Pydantic types remain for in-memory decorator use.

### 5) Drop `llm_configurations.rate_limits`
- **Why**: not referenced by service or API code today (only appears in old migration + model definition).\n+- **Required code updates**: remove from `migration_models.py` model and any select/serialization logic (if present).

## Correctness/consistency fixes (baseline must enforce)

### `kb_documents` must include FTS column used by runtime
Runtime keyword search uses `content_tsvector` (`pgvector_db.py`), so baseline must create:\n- `content_tsvector TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', content)) STORED`\n- GIN index on `content_tsvector`\n
### Avoid runtime-created divergent schema
`PGVectorDB._bootstrap()` has `CREATE TABLE IF NOT EXISTS kb_documents ...` logic. Baseline must create the canonical `kb_documents` table so bootstrap never creates a mismatched shape.\n
For the embedding column, baseline will define:\n- `embedding vector` (no fixed dimension) to support different embedders without schema churn.

