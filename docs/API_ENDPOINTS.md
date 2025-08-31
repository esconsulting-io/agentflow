# AgentFlow API Endpoints Documentation

## Endpoint Naming Conventions

### Standardized Patterns
- **Agents**: Use `{agent_id}` for unique agent identification
- **Tools**: Use `{tool_name}` for tool identification (tools are identified by name)
- **Sub-agents**: Use `{subagent_id}` for sub-agent identification (sub-agents are identified by name)
- **Knowledge Bases**: Use `{kb_id}` for knowledge base identification

### Rationale
- **agent_id**: Agents have unique IDs generated at creation time
- **tool_name**: Tools are identified by their unique names within an agent's context
- **subagent_id**: Sub-agents are identified by their unique IDs
- **kb_id**: Knowledge bases have unique IDs for global identification

## Complete API Endpoints

### Agent Management
```
GET    /agent                                     # List all agents
POST   /agents                                    # Create new agent
GET    /agent/{agent_id}                          # Get agent details
DELETE /agent/{agent_id}                          # Delete agent
GET    /agent/{agent_id}/config                   # Get agent configuration
```

#### List All Agents API

**Endpoint:** `GET /agent/`

**Description:** Retrieve a list of all registered agents with their metadata, capabilities, and statistics.

**Response Structure:**
```json
[
  {
    "id": "cad07da8-df6f-415d-98d6-dcd0faad3b18",
    "name": "MasterAgent",
    "description": "The primary agent that orchestrates and coordinates with specialized sub-agents",
    "icon": "command-line",
    "tool_count": 25,
    "sub_agent_count": 1,
    "capabilities": {
      "retrieval": false,
      "planning": false,
      "reasoning": false,
      "reflection": false
    }
  },
  {
    "id": "90372642-ace5-44f6-b6e4-5a19b5dfb11d",
    "name": "SalesforceAgent", 
    "description": "A specialized AI assistant for interacting with Salesforce data...",
    "icon": "cloud",
    "tool_count": 40,
    "sub_agent_count": 0,
    "capabilities": {
      "retrieval": false,
      "planning": false,
      "reasoning": false,
      "reflection": false
    }
  }
]
```

**Example Usage:**
```bash
curl -X GET http://localhost:8000/agent/
```

### Tool Management
```
GET    /agent/{agent_id}/tools                    # List agent tools
POST   /agent/{agent_id}/tools                    # Register new tool
GET    /agent/{agent_id}/tools/{tool_name}        # Get tool details
DELETE /agent/{agent_id}/tools/{tool_name}        # Unregister tool
```

### Sub-agent Management
```
GET    /agent/{agent_id}/subagents                        # List sub-agents
POST   /agent/{agent_id}/subagents                        # Register sub-agent
GET    /agent/{agent_id}/subagents/{subagent_id}        # Get sub-agent details
DELETE /agent/{agent_id}/subagents/{subagent_id}        # Unregister sub-agent
GET    /agent/{agent_id}/subagents/{subagent_id}/tools  # Get sub-agent tools
GET    /agent/{agent_id}/subagents/{subagent_id}/config # Get sub-agent config
```

### Prompt Configuration Management
```
GET    /agent/{agent_id}/prompts/blocks                   # List available prompt blocks
GET    /agent/{agent_id}/prompts/config                   # Get current prompt configuration
POST   /agent/{agent_id}/prompts/config                   # Save prompt configuration
PUT    /agent/{agent_id}/prompts/config                   # Update prompt configuration
DELETE /agent/{agent_id}/prompts/config                   # Reset to default configuration
POST   /agent/{agent_id}/prompts/preview                  # Generate prompt preview
POST   /agent/{agent_id}/prompts/validate                 # Validate prompt configuration
GET    /agent/{agent_id}/prompts/blocks/{block_id}        # Get block details

# Sub-agent prompt configuration
GET    /agent/{agent_id}/subagents/{subagent_id}/prompts/blocks   # List sub-agent prompt blocks
GET    /agent/{agent_id}/subagents/{subagent_id}/prompts/config   # Get sub-agent prompt config
POST   /agent/{agent_id}/subagents/{subagent_id}/prompts/config   # Save sub-agent prompt config
PUT    /agent/{agent_id}/subagents/{subagent_id}/prompts/config   # Update sub-agent prompt config
DELETE /agent/{agent_id}/subagents/{subagent_id}/prompts/config   # Reset sub-agent prompt config
POST   /agent/{agent_id}/subagents/{subagent_id}/prompts/preview  # Sub-agent prompt preview
```

### Execution Endpoints
```
POST   /agent/{agent_id}/chat                             # Execute agent with full control
POST   /agent/{agent_id}/tools/{tool_name}/run            # Run tool directly
POST   /agent/{agent_id}/call_tool/{tool_name}            # Call tool directly
POST   /agent/{agent_id}/subagents/{subagent_id}/run    # Run sub-agent directly
POST   /agent/{agent_id}/call_subagent/{subagent_id}    # Call sub-agent directly
```

### Capability Endpoints
```
POST   /agent/{agent_id}/capability/retrieve              # Use retrieval capability
POST   /agent/{agent_id}/capability/plan                  # Use planning capability
POST   /agent/{agent_id}/capability/reason                # Use reasoning capability
POST   /agent/{agent_id}/capability/reflect               # Use reflection capability
```

### Cancellation Endpoints
```
GET    /cancel/active-calls                               # List active executions
POST   /cancel/{call_id}                                  # Cancel specific execution
POST   /cancel/all                                        # Cancel all active executions
```

### Knowledge Base Endpoints
```
GET    /knowledge-bases                                   # List all knowledge bases
POST   /knowledge-bases                                   # Create knowledge base
POST   /knowledge-bases/preview                           # Preview chunking & suggestions for uploads
GET    /knowledge-bases/{kb_id}                           # Get knowledge base details
DELETE /knowledge-bases/{kb_id}                           # Delete knowledge base
POST   /knowledge-bases/{kb_id}/search                    # Search knowledge base
GET    /knowledge-bases/{kb_id}/content                   # Browse KB content
GET    /knowledge-bases/{kb_id}/summary                   # Get KB summary
POST   /knowledge-bases/{kb_id}/update-files              # Update files (multipart form: append|replace|remove)
POST   /knowledge-bases/{kb_id}/update-files-json         # Update files (JSON: remove only)
GET    /agent/{agent_id}/kb                               # List agent knowledge bases
POST   /agent/{agent_id}/kb/{kb_id}/search               # Search agent KB
```
#### Incremental File Updates

Form-data variant (existing):
```
POST /knowledge-bases/{kb_id}/update-files
Content-Type: multipart/form-data
action: append | replace | remove
files: File[] (for append/replace)
remove_filenames: string (JSON array string, single string, or comma-separated)
```

JSON variant (new; remove only):
```
POST /knowledge-bases/{kb_id}/update-files-json
Content-Type: application/json
{
  "action": "remove",
  "remove_filenames": ["doc1.pdf", "doc2.txt"]
}
```

Append/Replace via JSON (paths must be under uploads/knowledge_bases):
```
POST /knowledge-bases/{kb_id}/update-files-json
Content-Type: application/json
{
  "action": "append",   // or "replace"
  "file_paths": ["my_kb/newfile.txt", "my_kb/folder/other.pdf"]
}
```

Append/Replace via multipart (file upload):
```
POST /knowledge-bases/{kb_id}/update-files
Content-Type: multipart/form-data
action: append | replace
files: File[]
```

Successful response shape (both variants):
```json
{
  "message": "KB 'name' remove completed",
  "action": "remove",
  "files": 0,
  "chunks": 0,
  "status": "completed"
}
```


#### Knowledge Base Search API

**Endpoint:** `POST /knowledge-bases/{kb_id}/search`

**Request Body:**
```json
{
  "query": "string",                    // Search query
  "search_type": "semantic",            // "semantic", "keyword", or "hybrid"
  "top_k": 10,                         // Maximum results to return
  "similarity_threshold": 0.3,         // Min similarity for semantic results only
  "enable_query_rewrite": false,       // Enable LLM query rewriting
  "enable_query_expansion": false,     // Expand query with related terms
  "enable_hyde": false,                // Use HyDE technique
  "enable_surrounding_chunks": false,  // Include neighboring chunks
  "neighboring_chunks_count": 0,       // Number of neighboring chunks
  "metadata_filters": {},              // Optional metadata filters (supports $and/$or/$not, ranges, $in)
  "filters_sql": "metadata->>'section' = 'finance'", // Optional SQL predicate (PGVector pushdown; FAISS uses app-side prefilter)
  // Fusion and freshness controls (optional)
  "alpha": 0.6,                        // Weight semantic vs keyword (1.0 semantic only)
  "rrf_k": 60,                         // RRF fusion parameter
  "freshness_boost": true,             // Apply time-decay boosting using modified_date/created_date
  "freshness_half_life_days": 30,      // Half-life for time decay
  // Multi-vector blending (optional; requires embeddings for these fields)
  "title_alpha": 0.2,                  // Blend title/section_title similarity
  "field_alphas": {                    // Per-field weights (e.g., summary/description)
    "summary": 0.15,
    "description": 0.1
  },
  // Reranking (optional)
  "rerank": false,
  "reranker_model": "sentence-transformers/all-MiniLM-L6-v2"
}
```

**Response Structure:**
```json
{
  "results": [
    {
      "chunk": {
        "id": "chunk-uuid",
        "content": "document content...",
        "metadata": {
          "source_file": "document.txt",
          "chunk_number": 1,
          "source": "semantic",          // NEW: "semantic", "keyword", or "both"
          "score": 0.85,                 // NEW: Actual similarity/relevance score
          "bm25_score": 2.45,           // NEW: BM25 score (when available)
          "knowledge_base": "kb_name",
          "neighboring_chunks_applied": false
        },
        "source_file": "document.txt",
        "chunk_index": 1,
        "char_count": 500,
        "word_count": 75
      },
      "score": 0.85                     // NEW: Actual scores instead of 0.0
    }
  ],
  "total_results": 5,
  "search_metadata": {
    "query": "search query",
    "search_type": "hybrid",
    "top_k": 10,
    "similarity_threshold": 0.3,
    "threshold_applied_to": "semantic_only",  // NEW: Clarifies threshold behavior
    "explanation": "Semantic results filtered by similarity_threshold, keyword results not filtered, combined and limited by top_k"  // NEW: Search behavior explanation
  }
}
```

**Key Features:**
- **Real Scores**: Returns actual similarity scores instead of 0.0
- **Search Source Tracking**: `metadata.source` indicates if result came from `semantic`, `keyword`, or `both` methods
- **Smart Thresholding**: `similarity_threshold` only filters semantic results, keyword results pass through unfiltered
- **BM25 Scores**: Hybrid results include both semantic and BM25 scores when available
- **Search Explanations**: Response includes explanation of how parameters were applied
- **SQL Filtering (Optional)**: `filters_sql` allows server-side filtering on PGVector (sanitized). For FAISS, the system attempts a DuckDB-based prefilter for candidate IDs.

#### Knowledge Base Creation API

**Endpoint:** `POST /knowledge-bases`

Supports uploading multiple files and an optional zip archive:

Multipart form fields:

```
files: List[UploadFile]           # Optional multiple files
archive: UploadFile               # Optional .zip containing files/folders
name: str                         # KB name
description: str                  # KB description (auto-generated by LLM if empty and enrichment enabled)
tags: str                         # Comma-separated tags
group: str                        # Display group
search_type: str                  # Default search type
top_k: int                        # Default top_k
similarity_threshold: float       # Default threshold
chunk_size: int                   # Chunking size
chunk_overlap: int                # Chunk overlap
vector_db_type: str               # "faiss" (default), "chroma", or "pgvector"
user_metadata: str (JSON)         # Global metadata applied to all files
per_file_metadata: str (JSON)     # { "filename": { ... }, ... }
enable_llm_enrichment: bool       # If true: LLM summaries/topics per file and auto KB description if empty
enable_multi_vector: bool         # If true: compute/store additional embeddings (title/section/summary/description)
multi_vector_fields: str (JSON)   # e.g., '["title","section_title","summary","description"]'
default_title_alpha: float        # Optional KB-level default for title blending (0..1)
```

Notes:
- If `archive` is provided, the backend unpacks it and ingests supported files along with any `files` provided.
- When using `vector_db_type=pgvector`, ensure Postgres and the pgvector extension are available and env configured (`PG_DSN` or `PG_HOST/PORT/USER/PASSWORD/DATABASE`).
- For PGVector with multi-vector enabled, the system will create additional vector columns and ANN indexes per configured field and use in-SQL blended scoring at search time.

**Search Type Behavior:**
- `semantic`: Uses vector similarity, applies `similarity_threshold`
- `keyword`: Uses BM25 ranking, ignores `similarity_threshold`
- `hybrid`: Combines both methods, `similarity_threshold` only filters semantic results

**Advanced Retrieval Controls:**
- Fusion: `alpha` (semantic vs keyword), `rrf_k` (RRF parameter)
- Freshness: `freshness_boost`, `freshness_half_life_days`
- Multi-vector: `title_alpha`, `field_alphas` (per-field weights)
- Reranking: `rerank`, `reranker_model`
```

### File Attachment Endpoints
```
POST   /agents/{agent_id}/attachments                     # Upload file attachment
GET    /agents/{agent_id}/attachments                     # List file attachments  
GET    /agents/{agent_id}/attachments/{file_id}           # Get attachment details
PUT    /agents/{agent_id}/attachments/{file_id}           # Update attachment metadata
DELETE /agents/{agent_id}/attachments/{file_id}           # Delete attachment
```

## Consistency Rules

### ✅ Consistent Patterns
1. All agent-scoped endpoints start with `/agent/{agent_id}`
2. Sub-agent endpoints use consistent `{subagent_id}` parameter
3. Tool endpoints use consistent `{tool_name}` parameter
4. Knowledge base endpoints use consistent `{kb_id}` parameter

### ❌ Previous Inconsistencies (Fixed)
- Mixed `{sub_name}` and `{subagent_id}` parameters
- Inconsistent naming conventions across different endpoint files

## HTTP Status Codes

### Success Codes
- `200 OK` - Successful operation
- `201 Created` - Resource created successfully

### Error Codes
- `400 Bad Request` - Invalid request parameters
- `404 Not Found` - Resource not found
- `422 Unprocessable Entity` - Validation error
- `500 Internal Server Error` - Server error

## Best Practices

1. **Use descriptive parameter names** that clearly indicate what resource is being accessed
2. **Maintain consistency** across all endpoints in the same resource hierarchy
3. **Use appropriate HTTP methods** (GET for retrieval, POST for creation, DELETE for removal)
4. **Include proper error handling** with meaningful error messages
5. **Document parameter requirements** clearly in endpoint descriptions

## Migration Notes

### Changes Made
- Standardized all sub-agent endpoints to use `{subagent_id}` instead of mixed naming
- Updated parameter names in both management and execution endpoints
- Maintained backward compatibility where possible

### Breaking Changes
- Sub-agent endpoints now consistently use `{subagent_id}` parameter
- This affects URL structure for sub-agent operations

## Examples

### Working with Sub-agents
```bash
# List sub-agents
GET /agent/123e4567-e89b-12d3-a456-426614174000/subagents

# Get specific sub-agent
GET /agent/123e4567-e89b-12d3-a456-426614174000/subagents/SalesforceAgent

# Run sub-agent
POST /agent/123e4567-e89b-12d3-a456-426614174000/subagents/SalesforceAgent/run
```

### Working with Tools
```bash
# List tools
GET /agent/123e4567-e89b-12d3-a456-426614174000/tools

# Get specific tool
GET /agent/123e4567-e89b-12d3-a456-426614174000/tools/calculator

# Run tool
POST /agent/123e4567-e89b-12d3-a456-426614174000/tools/calculator/run
```

### Working with Cancellation
```bash
# List active executions
GET /cancel/active-calls
# Response: {"success": true, "active_calls": ["call-abc123", "call-def456"], "count": 2}

# Cancel specific execution
POST /cancel/call-abc123
# Response: {"success": true, "message": "Cancellation requested for call call-abc123", "call_id": "call-abc123"}

# Cancel all active executions  
POST /cancel/all
# Response: {"success": true, "message": "Cancellation requested for 2 active calls", "cancelled_calls": ["call-abc123", "call-def456"], "count": 2}
```

### Working with File Attachments
```bash
# Upload file attachment
POST /agents/123e4567-e89b-12d3-a456-426614174000/attachments
Content-Type: multipart/form-data
Form Data:
  file: [binary file data]
  conversation_id: "chat_session_001"
# Response: {"file_id": "file_abc123", "original_name": "document.pdf", "file_type": ".pdf", "file_size": 245760, "estimated_tokens": 1250, "summary": "Business proposal document", "uploaded_at": "2024-01-15T10:30:00Z"}

# List file attachments with filters
GET /agents/123e4567-e89b-12d3-a456-426614174000/attachments?conversation_id=chat_session_001&file_type=.pdf&query=proposal
# Response: {"attachments": [...], "total_count": 5, "query_params": {...}}

# Get attachment details
GET /agents/123e4567-e89b-12d3-a456-426614174000/attachments/file_abc123
# Response: {"file_id": "file_abc123", "original_name": "document.pdf", "parsed_content": "Full document text...", ...}

# Use attachments in chat (works with both universal and agent-specific attachments)
POST /agent/123e4567-e89b-12d3-a456-426614174000/run
{
  "message": "Analyze the attached documents and provide a summary",
  "conversation_id": "chat_session_001",
  "attachment_ids": ["file_abc123", "file_def456"],
  "conversation_history": []
}

# Universal Attachment Endpoints (NEW - No Agent Required)
# Upload file universally
POST /attachments
Content-Type: multipart/form-data
file: [binary file data]
conversation_id: "chat_session_001"
# Response: {"file_id": "file_xyz789", "original_name": "document.pdf", ...}

# List all attachments universally
GET /attachments
GET /attachments?conversation_id=chat_session_001&file_type=.pdf
# Response: {"attachments": [...], "total_count": 15}

# Get universal attachment details
GET /attachments/file_xyz789
# Response: {"metadata": {...}, "content": {...}}

# Delete universal attachment
DELETE /attachments/file_xyz789
# Response: {"message": "Attachment file_xyz789 deleted successfully"}

# Agent-Specific Attachment Endpoints (Preserved for Backward Compatibility)
# Delete agent-specific attachment
DELETE /agents/123e4567-e89b-12d3-a456-426614174000/attachments/file_abc123
# Response: {"success": true, "message": "File attachment deleted successfully"}
``` 

## Prompt Configuration Endpoints

### Overview
The prompt configuration endpoints allow you to customize agent and sub-agent system prompts using a modular block-based system. You can select from available prompt blocks, customize instructions, and generate previews before saving configurations.

### Get Available Prompt Blocks

**Endpoint:** `GET /agent/{agent_id}/prompts/blocks`

**Description:** Retrieve all available prompt blocks for an agent with metadata for building custom prompts.

**Response Structure:**
```json
{
  "blocks": [
    {
      "id": "role",
      "label": "Agent Role",
      "description": "Basic agent identity and role definition", 
      "category": "core",
      "type": "static",
      "tags": ["identity", "core"],
      "priority": 1000,
      "enabled": true,
      "configurable": false,
      "preview": "You are a highly capable, helpful, and expert AI assistant..."
    },
    {
      "id": "ui_formatting",
      "label": "UI Formatting",
      "description": "Rich UI rendering instructions",
      "category": "capabilities", 
      "type": "static",
      "tags": ["ui", "formatting"],
      "priority": 500,
      "enabled": true,
      "configurable": false,
      "preview": "Embed XML-style tags for rich UI rendering..."
    }
  ],
  "agent_defaults": ["role", "background", "communication", "instructions", "ui_formatting"],
  "available_categories": ["core", "capabilities", "execution", "context"]
}
```

**Example Usage:**
```bash
curl -X GET http://localhost:8000/agent/123e4567-e89b-12d3-a456-426614174000/prompts/blocks
```

### Get Current Prompt Configuration

**Endpoint:** `GET /agent/{agent_id}/prompts/config`

**Description:** Retrieve the current prompt configuration for an agent.

**Response Structure:**
```json
{
  "agent_name": "MasterAgent",
  "selected_blocks": ["role", "background", "communication", "ui_formatting"],
  "include_datetime": true,
  "include_tools": true,
  "custom_instructions": "Focus on providing helpful and accurate responses",
  "last_updated": "2024-01-15T10:30:00Z"
}
```

### Save Prompt Configuration

**Endpoint:** `POST /agent/{agent_id}/prompts/config`

**Description:** Save a new prompt configuration for an agent.

**Request Body:**
```json
{
  "selected_blocks": ["role", "background", "communication", "ui_formatting", "tool_guidance"],
  "include_datetime": true,
  "include_tools": true,
  "custom_instructions": "Always provide step-by-step explanations when possible"
}
```

**Response:** Same structure as GET configuration endpoint.

**Example Usage:**
```bash
curl -X POST http://localhost:8000/agent/123e4567-e89b-12d3-a456-426614174000/prompts/config \
  -H "Content-Type: application/json" \
  -d '{
    "selected_blocks": ["role", "background", "ui_formatting"],
    "include_datetime": true,
    "include_tools": true,
    "custom_instructions": "Be concise and direct in responses"
  }'
```

### Generate Prompt Preview

**Endpoint:** `POST /agent/{agent_id}/prompts/preview`

**Description:** Generate a live preview of the prompt with current selections without saving.

**Request Body:** Same as save configuration.

**Response Structure:**
```json
{
  "preview": "You are a highly capable AI assistant...",
  "full_prompt": "Complete assembled prompt text...",
  "blocks_used": ["role", "background", "ui_formatting"],
  "estimated_tokens": 450,
  "metadata": {
    "total_blocks": 3,
    "categories_used": ["core", "capabilities"],
    "has_custom_instructions": true
  }
}
```

### Validate Prompt Configuration

**Endpoint:** `POST /agent/{agent_id}/prompts/validate`

**Description:** Validate a prompt configuration before saving.

**Request Body:** Same as save configuration.

**Response Structure:**
```json
{
  "valid": true,
  "errors": [],
  "warnings": ["Missing recommended core block: instructions"]
}
```

### Reset Prompt Configuration

**Endpoint:** `DELETE /agent/{agent_id}/prompts/config`

**Description:** Reset agent prompt configuration to defaults.

**Response:** Default configuration structure.

### Sub-Agent Prompt Configuration

All prompt configuration endpoints are also available for sub-agents using the pattern:
`/agent/{agent_id}/subagents/{subagent_id}/prompts/*`

**Example:**
```bash
# Get sub-agent prompt blocks
GET /agent/123/subagents/456/prompts/blocks

# Save sub-agent prompt configuration  
POST /agent/123/subagents/456/prompts/config
{
  "selected_blocks": ["role", "communication"],
  "include_datetime": false,
  "include_tools": true,
  "custom_instructions": "Specialized instructions for sub-agent"
}
```

### Working with Prompt Configurations

```bash
# Complete workflow example
# 1. Get available blocks
GET /agent/123/prompts/blocks

# 2. Preview configuration
POST /agent/123/prompts/preview
{
  "selected_blocks": ["role", "background", "ui_formatting"],
  "include_datetime": true,
  "include_tools": false,
  "custom_instructions": "Test configuration"
}

# 3. Validate before saving
POST /agent/123/prompts/validate  
{
  "selected_blocks": ["role", "background", "ui_formatting"],
  "include_datetime": true,
  "include_tools": false,
  "custom_instructions": "Test configuration"
}

# 4. Save if valid
POST /agent/123/prompts/config
{
  "selected_blocks": ["role", "background", "ui_formatting"], 
  "include_datetime": true,
  "include_tools": false,
  "custom_instructions": "Final configuration"
}

# 5. Get current configuration
GET /agent/123/prompts/config

# 6. Reset when needed
DELETE /agent/123/prompts/config
``` 

## LiteLLM multi-provider support

To enable non-OpenAI providers via LiteLLM, set:

- `LLM_PROVIDER=litellm`
- Provide API keys per provider you use, e.g.:
  - `OPENAI_API_KEY` for `openai/*`
  - `ANTHROPIC_API_KEY` for `anthropic/*`
  - `GOOGLE_API_KEY` for `gemini/*`
  - `AZURE_API_KEY` and `AZURE_API_BASE` for `azure/*`
  - `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` for `bedrock/*`
  - `COHERE_API_KEY` for `cohere/*`
  - `TOGETHER_API_KEY` for `together/*`
  - `GROQ_API_KEY` for `groq/*`
  - `XAI_API_KEY` for `xai/*`

Optional fallbacks:

- `LITELLM_FALLBACK_MODELS="provider/modelA, provider/modelB"`
- `LITELLM_ENABLE_FALLBACKS=true`

Streaming is supported across providers. If a provider throws a mid-stream error, the system will fall back to a non-stream completion and continue emitting the result as a single chunk, preventing client regressions. 

## Knowledge Bases

### POST /knowledge-bases/preview

Preview chunking/enrichment on a subset of uploaded files without creating a KB.

Request (multipart/form-data):
- files: one or more files (supports .zip archives)
- chunk_size: number (default 500)
- chunk_overlap: number (default 50)
- chunking_strategy: string (recursive|character|semantic|markdown|html|code|json|token)
- enable_llm_enrichment: boolean
- user_metadata: JSON string (object)
- per_file_metadata: JSON string (filename -> object)
- max_files: number (optional; server-capped 1..5, default 3)
- max_chunks_per_file: number (optional; server-capped 1..20, default 5)

Response 200 (truncated):
```json
{
  "preview": {
    "files": [
      {
        "filename": "doc1.txt",
        "source_type": "file",
        "chunks": [
          { "id": "...", "chunk_index": 0, "content_preview": "...", "metadata": {"...": "..."}, "quality": {"token_count": 123, "character_count": 456, "word_count": 78} }
        ],
        "metrics": {
          "sampled_chunks": 5,
          "approx_word_count": 320,
          "approx_token_count": 980,
          "approx_character_count": 2100
        }
      }
    ],
    "chunking": { "chunk_size": 500, "chunk_overlap": 50, "chunking_strategy": "recursive" },
    "metrics": { "total_files_sampled": 2, "total_sampled_chunks": 10 },
    "supported_strategies": ["recursive", "character", "semantic", "markdown", "html", "code", "json", "token"],
    "warnings": ["Chunk overlap is high (>50% of size); may cause redundancy."]
  },
  "suggestions": {
    "user_metadata_keys": ["department", "keywords"],
    "multi_vector_fields": ["title", "summary"],
    "llm_enrichment_recommended": true
  }
}
```

Errors:
- 400 Invalid metadata JSON: detailed message
- 400 No files provided / no valid files in upload 

Notes:
- Future: optional `stream=true` (SSE) to progressively emit per-file preview events without blocking. Default JSON remains unchanged. 

## Streaming Preview (UI + API)

The preview endpoint supports progressive results via Server-Sent Events.

API (no change to default JSON behavior):
- Send `stream=true` (form field) to receive SSE events.
- Event types: `header`, `file`, `suggestions`, `done`, `error`.

UI Usage (TypeScript):
```ts
import { previewKnowledgeBaseStream } from '@/services/api.kb'

const controller = previewKnowledgeBaseStream(
  {
    files, // File[]
    chunk_size: 1000,
    chunk_overlap: 200,
    chunking_strategy: 'recursive',
    max_files: 3,
    max_chunks_per_file: 5,
  },
  {
    onHeader: (h) => { /* initialize header + chunking metadata */ },
    onFile: (f) => { /* append f to preview.files and update metrics */ },
    onSuggestions: (s) => { /* store suggestions */ },
    onDone: (d) => { /* finalize metrics */ },
    onError: (e) => { /* show error */ },
    onClose: () => { /* cleanup */ },
  }
)

// To cancel an in-flight preview
controller.abort()
```

Notes:
- When `stream` is omitted or false, the endpoint returns a single JSON response as before.
- The UI service also exposes the non-streaming `previewKnowledgeBase()` convenience function. 

### POST /knowledge-bases

Validation notes:
- user_metadata: must be a JSON object, e.g. {"department":"sales"}
- per_file_metadata: must be a JSON object mapping filename -> object
- multi_vector_fields: must be a JSON array of strings, e.g. ["title","summary"]

Requests that violate these constraints return 400 with a clear error message. 