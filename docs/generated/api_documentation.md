# AgentFlow API

**Version:** 1.0.0


    **AgentFlow** is a comprehensive AI agent framework for building production-ready AI applications.
    
    ## Features
    
    * **Agent Management**: Create, configure, and manage AI agents with different capabilities
    * **Knowledge Bases**: Upload documents and create searchable knowledge bases
    * **Tool Integration**: Register and use custom tools with agents
    * **Sub-Agent Support**: Create hierarchical agent structures
    * **Streaming Support**: Real-time streaming responses for interactive experiences
    * **Production Ready**: Built-in monitoring, logging, and error handling
    
    ## Quick Start
    
    1. **List Agents**: `GET /agents` - See all available agents
    2. **Create Agent**: `POST /agents` - Create a new agent with specific capabilities
    3. **Chat**: `POST /chat` - Interact with agents using natural language
    4. **Knowledge Bases**: `POST /knowledge-bases` - Upload documents for agent knowledge
    
    ## Authentication
    
    Currently, the API is open for development. Authentication will be added in future versions.
    
    ## Rate Limits
    
    No rate limits are currently enforced, but they may be added in production deployments.
    

## Table of Contents

- [Authentication](#authentication)
- [Endpoints](#endpoints)
- [Models](#models)
- [Error Handling](#error-handling)

## Authentication


    **AgentFlow** is a comprehensive AI agent framework for building production-ready AI applications.
    
    ## Features
    
    * **Agent Management**: Create, configure, and manage AI agents with different capabilities
    * **Knowledge Bases**: Upload documents and create searchable knowledge bases
    * **Tool Integration**: Register and use custom tools with agents
    * **Sub-Agent Support**: Create hierarchical agent structures
    * **Streaming Support**: Real-time streaming responses for interactive experiences
    * **Production Ready**: Built-in monitoring, logging, and error handling
    
    ## Quick Start
    
    1. **List Agents**: `GET /agents` - See all available agents
    2. **Create Agent**: `POST /agents` - Create a new agent with specific capabilities
    3. **Chat**: `POST /chat` - Interact with agents using natural language
    4. **Knowledge Bases**: `POST /knowledge-bases` - Upload documents for agent knowledge
    
    ## Authentication
    
    Currently, the API is open for development. Authentication will be added in future versions.
    
    ## Rate Limits
    
    No rate limits are currently enforced, but they may be added in production deployments.
    

## Endpoints


### Knowledge-Bases

#### GET /knowledge-bases

**Summary:** List Knowledge Bases

List all available knowledge bases with metadata.

**Responses:**

- `200`: Successful Response

---

#### POST /knowledge-bases

**Summary:** Create Knowledge Base

Create a new knowledge base from uploaded files.

**Request Body:**

Content-Type: `multipart/form-data`

```json
{
  "$ref": "#/components/schemas/Body_create_knowledge_base_knowledge_bases_post"
}
```

**Responses:**

- `201`: Successful Response
- `422`: Validation Error

---

#### GET /knowledge-bases/{id}

**Summary:** Get Knowledge Base

Get detailed information about a specific knowledge base.

**Parameters:**

- `id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### PUT /knowledge-bases/{id}

**Summary:** Update Knowledge Base

Update knowledge base configuration.

**Parameters:**

- `id` (path) (required): No description

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/KnowledgeBaseRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### DELETE /knowledge-bases/{id}

**Summary:** Delete Knowledge Base

Delete a knowledge base and all its data.

**Parameters:**

- `id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /knowledge-bases/{id}/files

**Summary:** List Kb Files

List all source files in a knowledge base.

**Parameters:**

- `id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /knowledge-bases/{id}/content

**Summary:** Browse Kb Content

Browse document chunks in a knowledge base with pagination.

**Parameters:**

- `id` (path) (required): No description
- `page` (query): No description
- `page_size` (query): No description
- `source_file` (query): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /knowledge-bases/{id}/search

**Summary:** Search Knowledge Base

Search a knowledge base.

**Parameters:**

- `id` (path) (required): No description

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/SearchRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /knowledge-bases/{id}/refresh

**Summary:** Refresh Knowledge Base

Refresh knowledge base from source files.

**Parameters:**

- `id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /knowledge-bases/{id}/summary

**Summary:** Get Kb Content Summary

Get a comprehensive content summary for a knowledge base.

**Parameters:**

- `id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /knowledge-bases/{id}/patterns

**Summary:** Search Content Patterns

Search for specific content patterns across the knowledge base.

**Parameters:**

- `id` (path) (required): No description

**Request Body:**

Content-Type: `application/json`

```json
{
  "type": "array",
  "items": {
    "type": "string"
  },
  "title": "Patterns"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /knowledge-bases/{id}/chunks/{chunk_id}

**Summary:** Get Chunk Details

Get detailed information about a specific chunk.

**Parameters:**

- `id` (path) (required): No description
- `chunk_id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /knowledge-bases/{id}/statistics

**Summary:** Get Kb Detailed Statistics

Get detailed statistics and analytics for a knowledge base.

**Parameters:**

- `id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


### Knowledge-Documents

#### GET /knowledge/document

**Summary:** Get Document Content

Get full document content for viewing in the document modal.

**Parameters:**

- `file_path` (query) (required): Path to the document file

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


### Agent-Management

#### GET /agent/{agent_id}

**Summary:** Get Agent Info

Get basic information about an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### DELETE /agent/{agent_id}

**Summary:** Remove Agent

Remove an agent from the registry.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/config

**Summary:** Get Agent Config

Get complete agent configuration.

**Parameters:**

- `agent_id` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/tools

**Summary:** List Tools

List all tools available to an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/tools

**Summary:** Register Tool

Register a new tool with an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/ToolRegistrationRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/tools/{tool_identifier}

**Summary:** Get Tool Info

Get detailed information about a specific tool.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `tool_identifier` (path) (required): The tool ID or name

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### DELETE /agent/{agent_id}/tools/{tool_identifier}

**Summary:** Unregister Tool

Unregister a tool from an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `tool_identifier` (path) (required): The tool ID or name

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/subagents

**Summary:** List Sub Agents

List all sub-agents available to an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/subagents

**Summary:** Register Sub Agent

Register a new sub-agent with an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/SubAgentRegistrationRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/subagents/{subagent_identifier}

**Summary:** Get Sub Agent Info

Get detailed information about a specific sub-agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `subagent_identifier` (path) (required): The sub-agent ID or name

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### DELETE /agent/{agent_id}/subagents/{subagent_identifier}

**Summary:** Unregister Sub Agent

Unregister a sub-agent from an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `subagent_identifier` (path) (required): The sub-agent ID or name

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/subagents/{subagent_identifier}/tools

**Summary:** Get Subagent Tools

Get tools available to a specific sub-agent.

**Parameters:**

- `agent_id` (path) (required): No description
- `subagent_identifier` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /agent/{agent_id}/subagents/{subagent_identifier}/config

**Summary:** Get Subagent Config

Get complete sub-agent configuration.

**Parameters:**

- `agent_id` (path) (required): No description
- `subagent_identifier` (path) (required): No description

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


### Agent-Execution

#### POST /agent/{agent_id}/run

**Summary:** Run Agent

Run an agent with the given message and return streaming events.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/RunRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/chat

**Summary:** Chat With Agent

Chat with an agent and return streaming events.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/ChatRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/achat

**Summary:** Async Chat With Agent

Async chat with an agent and return collected events.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/ChatRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/tools/{tool_identifier}/run

**Summary:** Run Tool Directly

Run a tool directly with the given arguments.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `tool_identifier` (path) (required): The tool ID or name

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/ToolCallRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/call_tool/{tool_identifier}

**Summary:** Call Tool Directly

Call a tool directly (alias for run_tool_directly).

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `tool_identifier` (path) (required): The tool ID or name

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/ToolCallRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/subagents/{subagent_identifier}/run

**Summary:** Run Sub Agent Directly

Run a sub-agent directly with the given message.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `subagent_identifier` (path) (required): The sub-agent ID or name

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/SubAgentCallRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/call_subagent/{subagent_identifier}

**Summary:** Call Sub Agent Directly

Call a sub-agent directly (alias for run_sub_agent_directly).

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `subagent_identifier` (path) (required): The sub-agent ID or name

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/SubAgentCallRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


### Agent-Capabilities

#### POST /agent/{agent_id}/capability/retrieve

**Summary:** Call Retrieval Capability

Call the retrieval capability of an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/CapabilityRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/capability/plan

**Summary:** Call Planning Capability

Call the planning capability of an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/CapabilityRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/capability/reason

**Summary:** Call Reasoning Capability

Call the reasoning capability of an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/CapabilityRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/capability/reflect

**Summary:** Call Reflection Capability

Call the reflection capability of an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/CapabilityRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


### Agent-Knowledge

#### GET /agent/{agent_id}/kb

**Summary:** List Agent Knowledge Bases

List all knowledge bases available to an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### POST /agent/{agent_id}/kb/{kb_id}/search

**Summary:** Search Agent Knowledge Base

Search a specific knowledge base available to an agent.

**Parameters:**

- `agent_id` (path) (required): The agent ID
- `kb_id` (path) (required): The knowledge base ID

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/KnowledgeBaseSearchRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


### System

#### GET /

**Summary:** Health Check

Check if the AgentFlow API server is running and responsive.

**Responses:**

- `200`: Server status and welcome message

---


### Agents

#### GET /agents

**Summary:** List All Agents

Retrieve a list of all registered AI agents with their capabilities and metadata.

**Responses:**

- `200`: Array of agent information objects with IDs and status

---


### Default

#### POST /agents

**Summary:** Create Agent

Create a new agent.

**Parameters:**

- `name` (query) (required): No description
- `description` (query): No description
- `icon` (query): No description
- `enable_retrieval` (query): No description
- `enable_planning` (query): No description
- `enable_reasoning` (query): No description
- `enable_reflection` (query): No description

**Request Body:**

Content-Type: `application/json`

```json
{
  "anyOf": [
    {
      "type": "object",
      "additionalProperties": true
    },
    {
      "type": "null"
    }
  ],
  "title": "Llm Config"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---

#### GET /tools

**Summary:** List All Tools

List all tools across all agents.

**Responses:**

- `200`: Successful Response

---

#### GET /system/info

**Summary:** Get System Info

Get comprehensive system information.

**Responses:**

- `200`: Successful Response

---

#### GET /health

**Summary:** Health Check

Comprehensive health check endpoint.

**Responses:**

- `200`: Successful Response

---

#### POST /chat

**Summary:** Chat

Legacy chat endpoint that uses the master agent.

This endpoint maintains backward compatibility with the old system
while using the new Event-based architecture internally.

**Request Body:**

Content-Type: `application/json`

```json
{
  "$ref": "#/components/schemas/AgentRequest"
}
```

**Responses:**

- `200`: Successful Response
- `422`: Validation Error

---


## Models

### AgentConfigResponse

Response model for agent configuration.

**Properties:**

- `name` (string) (required): No description
- `description` (unknown) (required): No description
- `icon` (unknown) (required): No description
- `llm_config` (object) (required): No description
- `system_prompt` (string) (required): No description
- `custom_instructions` (unknown) (required): No description
- `additional_context` (unknown) (required): No description
- `examples` (unknown) (required): No description
- `max_turns` (integer) (required): No description
- `enable_planning` (boolean) (required): No description
- `enable_reasoning` (boolean) (required): No description
- `enable_reflection` (boolean) (required): No description
- `enable_retrieval` (boolean) (required): No description
- `max_reflection_attempts` (integer) (required): No description
- `planning_config` (unknown) (required): No description
- `reasoning_config` (unknown) (required): No description
- `reflection_config` (unknown) (required): No description
- `retrieval_config` (unknown) (required): No description
- `knowledge_bases` (unknown) (required): No description
- `tool_count` (integer) (required): No description
- `sub_agent_count` (integer) (required): No description

---

### AgentInfo

Agent information response model.

**Properties:**

- `id` (string) (required): No description
- `name` (string) (required): No description
- `description` (unknown): No description
- `icon` (unknown): No description
- `tool_count` (integer): No description
- `sub_agent_count` (integer): No description
- `capabilities` (object): No description

---

### AgentRequest

Request to an agent via API.

**Properties:**

- `message` (string) (required): No description
- `message_id` (string) (required): No description
- `enabled_tools` (array): No description
- `history` (array): No description
- `stream` (boolean): No description
- `context` (unknown): No description
- `conversation_id` (string) (required): No description
- `error` (unknown): No description
- `enable_retrieval` (unknown): No description
- `enable_planning` (unknown): No description
- `enable_reasoning` (unknown): No description
- `enable_reflection` (unknown): No description

---

### Body_create_knowledge_base_knowledge_bases_post

**Properties:**

- `files` (array) (required): No description
- `name` (string) (required): No description
- `description` (string) (required): No description
- `tags` (string): No description
- `group` (string): No description
- `search_type` (string): No description
- `top_k` (integer): No description
- `similarity_threshold` (number): No description
- `chunk_size` (integer): No description
- `chunk_overlap` (integer): No description

---

### CapabilityRequest

Request model for capability endpoints.

**Properties:**

- `query` (string) (required): No description
- `conversation_history` (unknown): No description
- `call_id` (unknown): No description
- `original_query` (unknown): No description
- `response` (unknown): No description

---

### ChatRequest

Request model for chat endpoints.

**Properties:**

- `message` (string) (required): No description
- `conversation_id` (string) (required): No description
- `message_id` (string) (required): No description
- `conversation_history` (unknown): No description
- `model_override` (unknown): No description
- `temperature_override` (unknown): No description
- `max_turns` (unknown): No description
- `enable_retrieval` (unknown): No description
- `enable_planning` (unknown): No description
- `enable_reasoning` (unknown): No description
- `enable_reflection` (unknown): No description
- `max_reflection_attempts` (unknown): No description

---

### ErrorInfo

Standardized error information for all error types.

**Properties:**

- `message` (string) (required): Detailed error message
- `type` (string) (required): Type of error (e.g., 'ToolValidationError', 'ToolExecutionError', etc.)
- `details` (unknown): Additional context/details about the error
- `retryable` (boolean): Whether the error can be retried
- `tool_name` (unknown): Name of the tool that failed (if applicable)
- `inputs` (unknown): Inputs that caused the error (if applicable)

---

### ExecutionType

Simple call type identification.

---

### FileInfo

File information within a knowledge base.

**Properties:**

- `filename` (string) (required): No description
- `filepath` (string) (required): No description
- `size_bytes` (integer) (required): No description
- `size_mb` (number) (required): No description
- `file_type` (string) (required): No description
- `chunk_count` (unknown): No description
- `last_modified` (string) (required): No description
- `processing_status` (string) (required): No description

---

### HTTPValidationError

**Properties:**

- `detail` (array): No description

---

### HistoryMessage

Enhanced history message with support for nested agent and tool calls.

**Properties:**

- `role` (unknown) (required): No description
- `content` (string) (required): No description
- `message_id` (string): No description
- `tool_results` (unknown): No description
- `tool_calls` (unknown): No description
- `tool_call_id` (unknown): No description
- `parent_call_id` (unknown): No description
- `call_depth` (unknown): No description
- `timestamp` (unknown): No description
- `conversation_id` (unknown): No description
- `error` (unknown): No description

---

### KnowledgeBaseRequest

Request to update knowledge base configuration.

**Properties:**

- `description` (unknown): No description
- `tags` (unknown): No description
- `group` (unknown): No description
- `search_type` (unknown): No description
- `top_k` (unknown): No description
- `similarity_threshold` (unknown): No description
- `enable_query_rewrite` (unknown): No description
- `enable_reranking` (unknown): No description

---

### KnowledgeBaseSearchRequest

Request model for KB search.

**Properties:**

- `query` (string) (required): No description
- `limit` (integer): No description
- `threshold` (number): No description

---

### MessageRole

Standard roles used in chat messages.

---

### RunRequest

Request model for running agents, tools, or sub-agents.

**Properties:**

- `message` (string) (required): No description
- `conversation_id` (string) (required): No description
- `message_id` (string) (required): No description
- `conversation_history` (unknown): No description
- `model_override` (unknown): No description
- `temperature_override` (unknown): No description
- `max_turns` (unknown): No description
- `enable_retrieval` (unknown): No description
- `enable_planning` (unknown): No description
- `enable_reasoning` (unknown): No description
- `enable_reflection` (unknown): No description
- `max_reflection_attempts` (unknown): No description
- `stream` (boolean): No description
- `verbose` (boolean): No description

---

### SearchRequest

Request for knowledge base search functionality.

**Properties:**

- `query` (string) (required): No description
- `search_type` (string): No description
- `top_k` (integer): No description
- `similarity_threshold` (unknown): No description
- `enable_query_rewrite` (boolean): No description
- `enable_query_expansion` (boolean): No description
- `enable_hyde` (boolean): No description
- `enable_surrounding_chunks` (boolean): No description
- `neighboring_chunks_count` (integer): No description
- `metadata_filters` (unknown): No description

---

### SubAgentCallRequest

Request model for calling sub-agents directly.

**Properties:**

- `message` (string) (required): No description
- `conversation_id` (string) (required): No description
- `message_id` (string) (required): No description
- `conversation_history` (unknown): No description
- `model_override` (unknown): No description
- `temperature_override` (unknown): No description
- `max_turns` (unknown): No description
- `enable_retrieval` (unknown): No description
- `enable_planning` (unknown): No description
- `enable_reasoning` (unknown): No description
- `enable_reflection` (unknown): No description
- `max_reflection_attempts` (unknown): No description
- `additional_context` (string): No description

---

### SubAgentConfigResponse

Response model for subagent configuration.

**Properties:**

- `name` (string) (required): No description
- `description` (unknown) (required): No description
- `icon` (unknown) (required): No description
- `llm_config` (object) (required): No description
- `system_prompt` (string) (required): No description
- `custom_instructions` (unknown) (required): No description
- `additional_context` (unknown) (required): No description
- `examples` (unknown) (required): No description
- `max_turns` (integer) (required): No description
- `enable_planning` (boolean) (required): No description
- `enable_reasoning` (boolean) (required): No description
- `enable_reflection` (boolean) (required): No description
- `enable_retrieval` (boolean) (required): No description
- `max_reflection_attempts` (integer) (required): No description
- `planning_config` (unknown) (required): No description
- `reasoning_config` (unknown) (required): No description
- `reflection_config` (unknown) (required): No description
- `retrieval_config` (unknown) (required): No description
- `knowledge_bases` (unknown) (required): No description
- `tool_count` (integer) (required): No description
- `sub_agent_count` (integer) (required): No description

---

### SubAgentInfo

Sub-agent information response model.

**Properties:**

- `id` (string) (required): No description
- `name` (string) (required): No description
- `description` (unknown): No description
- `icon` (unknown): No description
- `tool_schema` (object): No description

---

### SubAgentRegistrationRequest

Request model for registering sub-agents.

**Properties:**

- `name` (string) (required): No description
- `description` (string) (required): No description
- `icon` (unknown): No description
- `llm_config` (unknown): No description
- `enable_retrieval` (boolean): No description
- `enable_planning` (boolean): No description
- `enable_reasoning` (boolean): No description
- `enable_reflection` (boolean): No description

---

### ToolCallRequest

Request model for calling tools directly.

**Properties:**

- `arguments` (object) (required): No description
- `conversation_id` (string) (required): No description
- `message_id` (string) (required): No description

---

### ToolInfo

Tool information response model.

**Properties:**

- `id` (string) (required): No description
- `name` (string) (required): No description
- `description` (unknown): No description
- `parameters` (object): No description
- `group` (unknown): No description
- `tags` (array): No description

---

### ToolInfoResponse

Response model for tool information.

**Properties:**

- `id` (string) (required): No description
- `name` (string) (required): No description
- `description` (unknown): No description
- `parameters` (object): No description
- `group` (unknown): No description
- `tags` (array): No description
- `examples` (unknown): No description

---

### ToolRegistrationRequest

Request model for registering tools.

**Properties:**

- `name` (string) (required): No description
- `description` (string) (required): No description
- `function_code` (string) (required): No description
- `parameters` (object): No description
- `tags` (array): No description
- `group` (unknown): No description

---

### ToolResponse

Response from a tool.

**Properties:**

- `name` (string) (required): No description
- `call_id` (string) (required): No description
- `result` (unknown): No description
- `error` (unknown): No description
- `execution_type` (unknown): No description
- `timestamp` (string): No description
- `metadata` (object): No description

---

### ValidationError

**Properties:**

- `loc` (array) (required): No description
- `msg` (string) (required): No description
- `type` (string) (required): No description

---


## Error Handling

The API uses standard HTTP status codes to indicate the success or failure of requests:

- `200 OK` - Request successful
- `201 Created` - Resource created successfully
- `400 Bad Request` - Invalid request parameters
- `401 Unauthorized` - Authentication required
- `403 Forbidden` - Access denied
- `404 Not Found` - Resource not found
- `422 Unprocessable Entity` - Validation error
- `500 Internal Server Error` - Server error

Error responses include a JSON object with error details:

```json
{
  "detail": "Error description",
  "error_type": "ErrorType",
  "status_code": 400
}
```

## Rate Limiting

Rate limiting information will be added here when implemented.

## SDKs and Code Examples

Code examples and SDK information will be added here.
