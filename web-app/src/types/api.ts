export interface Tool {
  name: string
  description: string
  inputSchema: Record<string, any>
}

export interface ToolResponse {
  name: string
  call_id: string
  result: any
  error?: string
  error_type?: string
}

export interface ToolCall {
  id: string
  function: {
    name: string
    arguments: string
  }
}

export interface AgentResponse {
  content: string
  tool_results?: ToolResponse[]
  error?: string
  error_type?: string
}

export interface AgentRequest {
  message: string
  enabled_tools?: string[]
  history?: Array<{
    role: 'user' | 'assistant'
    content: string
  }>
  stream?: boolean
}

// Define the ExecutionContext interface
export interface ExecutionContext {
  agent_name: string;
  agent_call_id: string;
  callable_type?: 'tool' | 'sub_agent' | 'master' | 'unknown' | 'sub_agent_content' | null; // Type of the callable generating the chunk or status
  tool_name?: string | null;          // Specific tool/sub-agent name for tool_* chunks
  tool_call_id?: string | null;       // Specific tool_call_id for tool_* chunks
  parent_agent_name?: string | null;  // Name of the agent that invoked a sub-agent
  parent_tool_call_id?: string | null;// ID of the call that invoked a sub-agent
  error_origin?: string | null;     // Optional indicator for where an error originated
  execution_call_id?: string | null; // ID of the call that invoked a sub-agent
  execution_id?: string;
  parent_execution_id?: string | null;
}

export interface StreamChunk {
  type: 'content' | 'tool_start' | 'tool_end' | 'error' | 'stream_end' | 'sub_agent_content' | 'sub_agent_raw_chunk' | string; // Allow other potential types like sub_agent_content
  content?: string | null;
  tool_call_id?: string | null; // Specific ID for tool_* chunks or parent ID for sub-agent chunks
  role?: 'user' | 'assistant' | 'tool' | 'error';
  name?: string | null; // Tool/Sub-agent name associated with the chunk
  tool_calls?: ToolCall[] | null; // For LLM initial tool planning (usually only on first assistant message)
  error?: {
    message: string;
    type?: string;
  } | null;
  parent_tool_call_id?: string | null; // DEPRECATED by execution_context, but keep for now? Or remove? Let's remove for clarity.
  sub_agent_context?: string | null; // DEPRECATED by execution_context, remove for clarity.

  // Add the new structured context field
  execution_context?: ExecutionContext | null;
  arguments?: any;
  icon?: string | null;
} 