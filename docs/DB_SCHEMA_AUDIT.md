# Postgres DB Schema Audit (pre-squash)

This document captures the **current effective schema surface area** implied by:

- Alembic migrations in `agentflow/migrations/versions/`
- SQLAlchemy models in `agentflow/framework/database/migration_models.py`
- Direct SQL usage in the runtime code

It is intended to be the checklist for the subsequent “used vs unused” mapping, and to highlight **schema drift** that must be corrected during the squash/reset.

## Current schema tables (per `framework/database/migration_models.py`)

### `agents`
- `agent_id` (varchar, PK)
- `name` (varchar, NOT NULL)
- `description` (text)
- `icon` (varchar)
- `icon_type` (varchar, NOT NULL, default `'heroicon'`)
- `created_by_user_id` (varchar, NULL) — Auth0 user ID string
- `implementation_type` (varchar, NOT NULL)
- `tool_count` (int, NOT NULL, default 0)
- `sub_agent_count` (int, NOT NULL, default 0)
- `llm_config` (json)
- `system_prompt` (text)
- `custom_instructions` (text)
- `additional_context` (json)
- `max_turns` (int, NOT NULL, default 10)
- `enable_planning` (bool, NOT NULL, default false)
- `enable_reflection` (bool, NOT NULL, default false)
- `enable_retrieval` (bool, NOT NULL, default false)
- `max_reflection_attempts` (int, NOT NULL, default 3)
- `max_conversation_messages` (int, NOT NULL, default 50)
- `target_conversation_messages` (int, NOT NULL, default 30)
- `preserve_recent_turns` (int, NOT NULL, default 10)
- `extra_metadata` (json)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)
- `is_active` (bool, NOT NULL, default true)

### `conversations`
- `conversation_id` (varchar, PK)
- `user_id` (varchar, NULL) — Auth0 user ID string
- `title` (varchar)
- `agent_id` (varchar, FK -> `agents.agent_id`, ON DELETE SET NULL)
- `agent_config` (json)
- `extra_metadata` (json)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)
- `is_active` (bool, NOT NULL)

### `conversation_parts`
- `part_id` (varchar, PK)
- `conversation_id` (varchar, FK -> `conversations.conversation_id`, ON DELETE CASCADE)
- `part_type` (varchar, NOT NULL) — `user | system | agent | tool | sub_agent`
- `seq` (int, NOT NULL)
- `content` (text)
- `enrichment_data` (json)
- `call_id` (varchar)
- `parent_call_id` (varchar)
- `root_call_id` (varchar)
- `tool_name` (varchar)
- `input_data` (json)
- `output_data` (json)
- `error_info` (json)
- `status` (varchar) — `running | completed | failed | cancelled`
- `started_at` (timestamp, NOT NULL)
- `completed_at` (timestamp)
- `duration_ms` (int)
- `display_metadata` (json)
- `extra_metadata` (json)

### `attachments`
- `attachment_id` (varchar, PK)
- `conversation_id` (varchar, NULL, FK -> `conversations.conversation_id`, ON DELETE SET NULL)
- `part_id` (varchar, NULL, FK -> `conversation_parts.part_id`, ON DELETE SET NULL)
- `filename` (varchar, NOT NULL)
- `file_type` (varchar, NOT NULL)
- `file_size` (int, NOT NULL)
- `content_type` (varchar)
- `file_path` (varchar, NOT NULL)
- `extra_metadata` (json)
- `uploaded_at` (timestamp, NOT NULL)

### `artifacts`
- `artifact_id` (varchar(36), PK)
- `conversation_id` (varchar, NOT NULL, FK -> `conversations.conversation_id`, ON DELETE CASCADE)
- `artifact_type` (varchar, NOT NULL)
- `content` (jsonb, NOT NULL)
- `state` (jsonb, NOT NULL, default `'{}'`)
- `created_by_part_id` (varchar) — soft reference
- `updated_by_part_id` (varchar) — soft reference
- `created_at` (timestamptz, NOT NULL)
- `updated_at` (timestamptz, NOT NULL)

### `execution_metrics`
- `metric_id` (varchar, PK)
- `call_id` (varchar, NOT NULL) — logical join to `conversation_parts.call_id` (no FK)
- `conversation_id` (varchar, NOT NULL, FK -> `conversations.conversation_id`, ON DELETE CASCADE)
- `execution_type` (varchar, NOT NULL)
- `total_tokens` (int, default 0)
- `input_tokens` (int, default 0)
- `output_tokens` (int, default 0)
- `total_cost` (float, default 0.0)
- `llm_calls` (int, default 0)
- `models_used` (json)
- `duration_ms` (int)
- `success` (bool, default true)
- `error_type` (varchar)
- `error_message` (text)
- `custom_metrics` (json)
- `timestamp` (timestamp, NOT NULL)

### `tools`
- `tool_id` (uuid, PK)
- `created_by_user_id` (varchar, NULL)
- `name` (varchar, NOT NULL, UNIQUE)
- `description` (text)
- `function_code` (text, NULL)
- `configuration` (jsonb)
- `is_system_tool` (bool, NOT NULL, default false)
- `tool_type` (varchar, NOT NULL, default `'custom'`)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)
- `is_active` (bool, NOT NULL, default true)
- `extra_metadata` (jsonb)

### `agent_subagents`
- `parent_id` (varchar, PK, FK -> `agents.agent_id`, ON DELETE CASCADE)
- `child_id` (varchar, PK, FK -> `agents.agent_id`, ON DELETE CASCADE)
- `config` (jsonb, default `'{}'`)
- `created_at` (timestamp, NOT NULL)

### `agent_tools`
- `agent_id` (varchar, PK, FK -> `agents.agent_id`, ON DELETE CASCADE)
- `tool_name` (varchar, PK) — note: by name, not tool_id
- `config` (jsonb, default `'{}'`)
- `is_active` (bool, NOT NULL, default true)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)

### `knowledge_bases`
- `id` (uuid, PK)
- `name` (varchar, NOT NULL, UNIQUE)
- `is_public` (bool, NOT NULL, default false)
- `created_by_user_id` (varchar, NULL)
- `description` (text)
- `config` (jsonb, NOT NULL)
- `s3_bucket` (varchar)
- `s3_prefix` (varchar)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)
- `is_active` (bool, NOT NULL, default true)
- `extra_metadata` (jsonb)

### `kb_documents`
- `id` (varchar, PK)
- `kb_id` (uuid, NOT NULL, FK -> `knowledge_bases.id`, ON DELETE CASCADE)
- `document_id` (varchar, NOT NULL)
- `chunk_index` (int, NOT NULL)
- `content` (text, NOT NULL)
- `chunk_metadata` (jsonb)
- `source_file` (varchar, NOT NULL)
- `s3_key` (varchar)
- `file_hash` (varchar(64))
- `file_modified_at` (timestamp)
- `s3_etag` (varchar)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)
- Note: vector column is added dynamically by the pgvector layer.

### `agent_kbs`
- `agent_id` (varchar, PK, FK -> `agents.agent_id`, ON DELETE CASCADE)
- `kb_id` (uuid, PK, FK -> `knowledge_bases.id`, ON DELETE CASCADE)
- `config` (jsonb, default `'{}'`)
- `is_active` (bool, NOT NULL, default true)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)

### `user_settings`
- `id` (uuid, PK, default `gen_random_uuid()`)
- `user_id` (varchar, NOT NULL, UNIQUE) — Auth0 user ID string
- `settings` (jsonb, NOT NULL)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)

### `llm_configurations`
- `id` (int, PK)
- `uuid` (varchar(36), NOT NULL, UNIQUE)
- `provider` (varchar, NOT NULL) — backed by enum in older migrations
- `encrypted_api_key` (text)
- `key_source` (varchar, NOT NULL, default `'syncly'`)
- `model_preferences` (jsonb)
- `rate_limits` (jsonb)
- `is_active` (bool, NOT NULL, default true)
- `created_by_user_id` (varchar, NOT NULL)
- `updated_by_user_id` (varchar, NOT NULL)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)
- `deleted_at` (timestamp)

## Additional tables created by migrations and used in code (schema drift)

These tables are created/used, but are **not represented** in `framework/database/migration_models.py` today.

### `prompt_configurations` (migration `028_add_prompt_configurations.py`)
Used by `framework/services/prompt_config_store.py`.
- `id` (uuid, PK)
- `config_key` (varchar, NOT NULL, UNIQUE)
- `selected_blocks` (jsonb, NOT NULL)
- `include_datetime` (bool, NOT NULL, default true)
- `custom_instructions` (text)
- `block_overrides` (jsonb)
- `custom_blocks` (jsonb)
- `block_order` (jsonb)
- `created_at` (timestamp, NOT NULL)
- `updated_at` (timestamp, NOT NULL)

## Critical migration correctness issue (must be fixed by squash)

### `artifacts` table is referenced but not created by migrations
- Code uses `artifacts` and migrations update it (`038`, `039`, `041`), but there is **no `op.create_table('artifacts'...)`** in the current `migrations/versions/*` set.\n+- Result: a brand-new tenant DB provision that runs `alembic upgrade head` would fail unless `artifacts` is created out-of-band.\n+- The squash/baseline migration will create `artifacts` explicitly.\n+
