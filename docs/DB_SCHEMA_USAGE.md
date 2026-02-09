# Postgres DB Schema Usage Map (code audit)

This is the **table-by-table usage map** for the current codebase. It is used to decide what to **keep / simplify / drop** during the migration squash.

Legend:
- **Writes**: insert/update/delete paths
- **Reads**: select/filter/sort paths
- **Notes**: redundancy / drift / suspected-unused columns

## `agents`
- **Writes**
  - `framework/database/postgresql.py`: `create_agent`, `upsert_agent`, `update_agent`, `delete_agent`
  - `scripts/seed_system_agents.py`: upserts system agents; updates `tool_count` / `sub_agent_count` via `agent_tools` / `agent_subagents`
  - `framework/services/subagent_service.py`: creates/updates/deletes user sub-agents via DB interface
- **Reads**
  - `framework/database/postgresql.py`: `get_agent`, `get_agent_by_name`, `list_agents`, `search_agents`, stats queries
  - `framework/agents/agent_factory.py`: loads agent record to instantiate agents
  - `app/endpoints/subagents.py`: reads agent + exposes agent properties, but uses `agent_kbs` for KBs (not `agents.knowledge_bases`)
- **Notes**
  - **Redundant**: `agents.knowledge_bases` duplicates `agent_kbs` (the junction table is already the source of truth in endpoints/factory).
  - **Likely-derivable**: `tool_count`, `sub_agent_count` can be computed from junction tables; currently actively populated by seeding scripts.

## `agent_subagents`
- **Writes**
  - `framework/services/subagent_service.py`: inserts relationships on sub-agent creation
  - `scripts/seed_system_agents.py`: inserts/repairs MainAgent relationships
- **Reads**
  - `framework/services/subagent_service.py`: lists sub-agents for a parent
  - `framework/agents/agent_factory.py`: loads sub-agents for MainAgent

## `agent_tools`
- **Writes**
  - `framework/database/postgresql.py`: `assign_tool_to_agent` upserts active assignment
  - `scripts/seed_system_tools.py` (indirect): uses DB helper(s) to seed tools + assigns to agents
- **Reads**
  - `framework/database/postgresql.py`: `get_agent_tool_names`
  - `framework/agents/agent_factory.py`: selects tool_name and registers tools from in-memory registry
- **Notes**
  - Uses `tool_name` instead of `tool_id`. This matches runtime behavior (registry lookup by name).

## `tools`
- **Writes**
  - `framework/database/postgresql.py`: `upsert_tool`, `update_tool`, `delete_tool`
  - `framework/services/tool_service.py`: inserts tools via raw SQL into `tools`
  - `scripts/seed_system_tools.py`: upserts "system tools" into `tools` (name-unique)
- **Reads**
  - `framework/database/postgresql.py`: `get_tool`, `get_tool_by_name`, `list_tools`
  - `framework/services/tool_service.py`: reads by tool_id / lists tools

## `conversations`
- **Writes**
  - `framework/services/conversation_service.py`: `create_conversation`, `update_conversation`, `delete_conversation`
  - `framework/database/postgresql.py`: `create_conversation`, `update_conversation`, `delete_conversation`
- **Reads**
  - `app/endpoints/conversations.py`: list/get/update/delete conversations
  - `framework/services/conversation_service.py`: list/get/search
  - `framework/database/postgresql.py`: list/search queries (join with `conversation_parts` for content search)

## `conversation_parts`
- **Writes**
  - `framework/services/conversation_service.py`: writes user message parts
  - `framework/services/execution_service.py`: writes/updates tool and sub-agent execution parts; records agent text segments
  - `framework/database/postgresql.py`: `create_conversation_part`, `update_conversation_part` and related queries
- **Reads**
  - `app/endpoints/conversations.py`: returns parts for conversation UI
  - `framework/services/conversation_service.py`: stats and seq logic
  - `framework/services/execution_service.py`: reads to compute duration when completing a part

## `attachments`
- **Writes**
  - `framework/database/postgresql.py`: `create_attachment`, `update_attachment_part`, `delete_attachment`
  - `app/endpoints/attachments.py`: upload/link flows (via attachment service + DB interface)
- **Reads**
  - `framework/database/postgresql.py`: `get_attachment`, `get_part_attachments`, `get_conversation_attachments`, `search_attachments`
  - prompt/vision flows pull attachment content (file storage path + metadata)

## `artifacts`
- **Writes**
  - `framework/services/artifact_service.py`: create/update artifact state/content (via DB interface)
  - `framework/database/postgresql.py`: `create_artifact`, `update_artifact_state`, `update_artifact_content`
- **Reads**
  - `app/endpoints/artifacts.py`: get/list artifacts for a conversation
  - `framework/services/artifact_service.py`: get/get_by_conversation for context builder
- **Notes**
  - Must exist in baseline migration (currently referenced by code/migrations but not created in the existing migration chain).

## `execution_metrics`
- **Writes**
  - `framework/services/execution_service.py`: logs LLM metrics into `execution_metrics`
  - `framework/database/postgresql.py`: `create_execution_metric`
- **Reads**
  - `framework/database/postgresql.py`: per-call/per-conversation metrics + aggregated summary (`get_metrics_summary`, usage stats)
  - `framework/services/conversation_service.py` + `execution_service.py`: returns metrics summary in stats endpoints

## `user_settings`
- **Writes**
  - `framework/database/postgresql.py`: `upsert_user_settings`
  - settings service layer (via DB interface)
- **Reads**
  - prompt builder flows read user settings (e.g. model selection / preferences)

## `prompt_configurations`
- **Writes**
  - `framework/services/prompt_config_store.py`: upsert/delete via raw SQL (`INSERT ... ON CONFLICT`)
- **Reads**
  - `app/endpoints/prompts.py`: reads config via `get_prompt_config_async`, and caches for synchronous access
- **Notes**
  - Currently missing from `framework/database/migration_models.py` but actively used.

## `llm_configurations`
- **Writes**
  - `framework/services/tenant_llm_service.py`: create/update/soft-delete configs
  - `app/endpoints/llm.py`: save/update/delete configs (API)
- **Reads**
  - `framework/services/tenant_llm_service.py`: determines whether tenant uses custom keys
  - `app/endpoints/llm.py`: list configs
- **Notes**
  - `rate_limits` appears unused in app/service code (candidate to drop).

## `knowledge_bases`
- **Writes**
  - `framework/knowledge/knowledge_base.py`: `save_to_database` upserts rows
- **Reads**
  - `framework/knowledge/knowledge_base.py`: loads KB by id/name
  - `app/endpoints/knowledge_bases/*`: KB CRUD/search (via KnowledgeBase facade)

## `kb_documents`
- **Writes**
  - `framework/knowledge/vectordb/pgvector_db.py`: inserts/updates chunk rows via asyncpg; may also bootstrap table/indexes if missing
- **Reads**
  - `framework/knowledge/vectordb/pgvector_db.py`: search/fetch chunk operations
- **Notes**
  - Because `PGVectorDB` has `CREATE TABLE IF NOT EXISTS ...` logic, the baseline migration should create `kb_documents` with the correct schema so bootstrap never creates a divergent schema.

## `agent_kbs`
- **Writes**
  - `framework/database/postgresql.py`: `assign_kb_to_agent`, `unassign_kb_from_agent`
  - `framework/services/subagent_service.py`: assigns KBs for user agents
- **Reads**
  - `framework/database/postgresql.py`: `get_agent_kb_ids`
  - `framework/agents/agent_factory.py`: loads KB IDs for agent instance
  - `app/endpoints/subagents.py`: returns KB IDs for agents/subagents
