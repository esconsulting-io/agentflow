# AgentFlow API Endpoints Documentation

## Endpoint Naming Conventions

### Standardized Patterns
- **Agents**: Use `{agent_id}` for unique agent identification
- **Tools**: Use `{tool_name}` for tool identification (tools are identified by name)
- **Sub-agents**: Use `{subagent_name}` for sub-agent identification (sub-agents are identified by name)
- **Knowledge Bases**: Use `{kb_id}` for knowledge base identification

### Rationale
- **agent_id**: Agents have unique IDs generated at creation time
- **tool_name**: Tools are identified by their unique names within an agent's context
- **subagent_name**: Sub-agents are identified by their unique names within an agent's context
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
GET    /agent/{agent_id}/subagents/{subagent_name}        # Get sub-agent details
DELETE /agent/{agent_id}/subagents/{subagent_name}        # Unregister sub-agent
GET    /agent/{agent_id}/subagents/{subagent_name}/tools  # Get sub-agent tools
GET    /agent/{agent_id}/subagents/{subagent_name}/config # Get sub-agent config
```

### Execution Endpoints
```
POST   /agent/{agent_id}/chat                             # Execute agent with full control
POST   /agent/{agent_id}/tools/{tool_name}/run            # Run tool directly
POST   /agent/{agent_id}/call_tool/{tool_name}            # Call tool directly
POST   /agent/{agent_id}/subagents/{subagent_name}/run    # Run sub-agent directly
POST   /agent/{agent_id}/call_subagent/{subagent_name}    # Call sub-agent directly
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
GET    /knowledge-bases/{kb_id}                           # Get knowledge base details
DELETE /knowledge-bases/{kb_id}                           # Delete knowledge base
POST   /knowledge-bases/{kb_id}/search                    # Search knowledge base
GET    /knowledge-bases/{kb_id}/content                   # Browse KB content
GET    /knowledge-bases/{kb_id}/summary                   # Get KB summary
GET    /agent/{agent_id}/kb                               # List agent knowledge bases
POST   /agent/{agent_id}/kb/{kb_id}/search               # Search agent KB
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
  "metadata_filters": {}               // Optional metadata filters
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

**Search Type Behavior:**
- `semantic`: Uses vector similarity, applies `similarity_threshold`
- `keyword`: Uses BM25 ranking, ignores `similarity_threshold`
- `hybrid`: Combines both methods, `similarity_threshold` only filters semantic results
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
2. Sub-agent endpoints use consistent `{subagent_name}` parameter
3. Tool endpoints use consistent `{tool_name}` parameter
4. Knowledge base endpoints use consistent `{kb_id}` parameter

### ❌ Previous Inconsistencies (Fixed)
- Mixed `{sub_name}` and `{subagent_name}` parameters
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
- Standardized all sub-agent endpoints to use `{subagent_name}` instead of mixed naming
- Updated parameter names in both management and execution endpoints
- Maintained backward compatibility where possible

### Breaking Changes
- Sub-agent endpoints now consistently use `{subagent_name}` parameter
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