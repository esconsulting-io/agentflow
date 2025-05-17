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
  master_invoking_tool_call_id?: string;
}

// Add new specific string literal types for planner chunks
export type PlannerChunkType = 
  | 'planner_start'
  | 'planner_content_chunk'
  | 'planner_step'
  | 'planner_error'
  | 'planner_end';

export interface BaseStreamChunk {
  type: string; // Base type, will be narrowed by specific interfaces
  conversation_id?: string;
  message_id?: string;
  execution_context?: ExecutionContext | null;
  parent_execution_context?: ExecutionContext | null; // Add parent context for sub-agent forwarding
  role?: 'user' | 'assistant' | 'tool' | 'error' | 'system'; 
  tool_call_id?: string | null;
}

export interface ContentChunk extends BaseStreamChunk {
  type: 'content';
  content: string;
}

export interface ToolStartChunk extends BaseStreamChunk {
  type: 'tool_start';
  name: string;
  tool_call_id: string;
  arguments?: any;
  icon?: string | null;
}

export interface ToolEndChunk extends BaseStreamChunk {
  type: 'tool_end';
  name: string;
  tool_call_id: string;
  content?: string | null; // Tool result, often serialized JSON
  icon?: string | null;
  has_error?: boolean;
}

export interface ErrorChunk extends BaseStreamChunk {
  type: 'error' | 'error_chunk'; // 'error' seems to be used, 'error_chunk' is from Python
  error: {
    message: string;
    type?: string;
    details?: any; // Based on Python create_error_chunk
  };
  name?: string; // Tool name if error is tool-related
}

export interface StreamStartChunk extends BaseStreamChunk {
  type: 'stream_start';
}

export interface StreamEndChunk extends BaseStreamChunk {
  type: 'stream_end';
}

// --- Planner Chunk Interfaces (Simplified) ---
export interface PlannerStartChunk extends BaseStreamChunk {
  type: 'planner_start';
}

export interface PlannerContentChunk extends BaseStreamChunk {
  type: 'planner_content_chunk';
  content: string; // This is the raw text delta of the plan
}

export interface PlannerErrorChunk extends BaseStreamChunk {
  type: 'planner_error';
  error: string | { message: string; type?: string; details?: any };
  details?: string; 
}

export interface PlannerEndChunk extends BaseStreamChunk {
  type: 'planner_end';
  full_plan_text?: string;    // If backend might send a pre-formatted full string
  plan_needed?: boolean;      // From your log
  plan_steps?: string[];      // From your log (array of strings)
  reasoning?: string;         // From your log
}

// Existing types from your file, ensure they align or adapt
export interface SubAgentContentChunk extends BaseStreamChunk {
  type: 'sub_agent_content';
  content?: string | null;
}

export interface SubAgentRawChunk extends BaseStreamChunk {
  type: 'sub_agent_raw_chunk';
  content?: string | null; // Or 'chunk: any;' if it's truly raw
}

export interface TurnBoundaryChunk extends BaseStreamChunk {
  type: 'turn_boundary';
}
// Keep ToolCall if it's used for the initial assistant message with tool plans
export interface ToolCall {
  id: string;
  type: 'function';
  function: {
    name: string;
    arguments: string; // JSON string
  };
}

// Update the main StreamChunk union type
export type StreamChunk =
  | ContentChunk
  | ToolStartChunk
  | ToolEndChunk
  | ErrorChunk
  | StreamStartChunk
  | StreamEndChunk
  | SubAgentContentChunk
  | SubAgentRawChunk
  | PlannerStartChunk
  | PlannerContentChunk
  | PlannerErrorChunk
  | PlannerEndChunk
  | TurnBoundaryChunk; 