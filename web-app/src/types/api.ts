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

// NEW: Updated ExecutionContext to match backend structure
export interface ExecutionContext {
  conversation_id: string;
  message_id: string;
  run_id: string;
  call_id: string;
  agent_name: string;
  // Optional fields that may be present depending on context
  parent_call_id?: string;
  tool_name?: string;
  tool_call_id?: string;
  execution_level?: 'master_agent' | 'sub_agent' | 'standard_tool';
  current_depth?: number;
}

// UPDATED: Simplified BaseStreamChunk to match actual backend structure
export interface BaseStreamChunk {
  type: string;
  conversation_id: string;
  message_id: string;
  agent_name: string;
  execution_level: 'master_agent' | 'sub_agent' | 'standard_tool';
  call_id: string;
  root_call_id?: string;
  parent_call_id?: string;
  role?: 'user' | 'assistant' | 'tool' | 'system';
  timestamp?: string;
  global_sequence?: number;
  agent_sequence?: number;
  chunk_id?: string;
  is_final_chunk?: boolean;
  content?: string | null;
  error?: any;
  result?: any;
  agent_metadata?: Record<string, any>;
}

// UPDATED: All chunk interfaces now extend the updated BaseStreamChunk
export interface ContentChunk extends BaseStreamChunk {
  type: 'content';
  content: string;
}

export interface ToolStartChunk extends BaseStreamChunk {
  type: 'tool_start';
  tool_name: string;  // Changed from 'name' to 'tool_name' to match backend
  tool_call_id: string;
  parent_tool_call_id?: string;
  arguments?: any;
  icon?: string | null;
  tool_request_batch_id?: string | null; // NEW: For grouping concurrent tool calls
}

export interface ToolEndChunk extends BaseStreamChunk {
  type: 'tool_end';
  tool_name: string;  // Changed from 'name' to 'tool_name' to match backend  
  tool_call_id: string;
  parent_tool_call_id?: string;
  has_error?: boolean;
  icon?: string | null;
}

export interface ErrorChunk extends BaseStreamChunk {
  type: 'error';
  error: {
    message: string;
    type?: string;
    details?: any;
  };
  tool_name?: string; // Changed from 'name' to 'tool_name'
  tool_call_id?: string;
}

export interface StreamStartChunk extends BaseStreamChunk {
  type: 'stream_start';
}

export interface StreamEndChunk extends BaseStreamChunk {
  type: 'stream_end';
  error?: string; // If stream ended due to error
  is_final?: boolean;
}

// UPDATED: Planning chunk interfaces to match actual backend structure
export interface PlanningStartChunk extends BaseStreamChunk {
  type: 'planning_start';
}

export interface PlanningDataChunk extends BaseStreamChunk {
  type: 'planning_data';
  content: string;
}

export interface PlanningResultChunk extends BaseStreamChunk {
  type: 'planning_result';
  result: {
    requires_plan: boolean;
    thoughts: string;
    plan_steps: string[];
    error?: string | null;
  };
}

export interface PlanningEndChunk extends BaseStreamChunk {
  type: 'planning_end';
}

// UPDATED: Thinking chunk interfaces to match actual backend structure  
export interface ThinkingStartChunk extends BaseStreamChunk {
  type: 'thinking_start';
}

export interface ThinkingDataChunk extends BaseStreamChunk {
  type: 'thinking_data';
  content: string;
}

export interface ThinkingResultChunk extends BaseStreamChunk {
  type: 'thinking_result';
  result: {
    thoughts: string;
    error?: string | null;
  };
}

export interface ThinkingEndChunk extends BaseStreamChunk {
  type: 'thinking_end';
}

// UPDATED: Reflection chunk interfaces to match actual backend structure
export interface ReflectionStartChunk extends BaseStreamChunk {
  type: 'reflection_start';
}

export interface ReflectionCritiqueDataChunk extends BaseStreamChunk {
  type: 'reflection_critique_data';
  content: string;
}

export interface ReflectionRefinementDataChunk extends BaseStreamChunk {
  type: 'reflection_refinement_data';
  content: string;
}

export interface ReflectionResultChunk extends BaseStreamChunk {
  type: 'reflection_result';
  result: {
    is_adequate: boolean;
    critique?: string | null;
    refined_response?: string | null;
    error?: string | null;
  };
}

export interface ReflectionEndChunk extends BaseStreamChunk {
  type: 'reflection_end';
}

// UPDATED: Sub-agent chunk interfaces
export interface SubAgentStartChunk extends BaseStreamChunk {
  type: 'sub_agent_start';
}

export interface SubAgentStepChunk extends BaseStreamChunk {
  type: 'sub_agent_step';
  content?: string;
}

export interface SubAgentEndChunk extends BaseStreamChunk {
  type: 'sub_agent_end';
}

export interface SubAgentFinalResponseChunk extends BaseStreamChunk {
  type: 'sub_agent_final_response';
  content: string;
}

// UPDATED: Status chunk interface
export interface StatusChunk extends BaseStreamChunk {
  type: 'status';
  content: string;
  level: 'info' | 'warning' | 'error';
  agent: string;
}

// System chunk interface
export interface SystemChunk extends BaseStreamChunk {
  type: 'system';
  content?: string;
}

// Knowledge base chunk interfaces
export interface KnowledgeStartChunk extends BaseStreamChunk {
  type: 'knowledge_start';
  content?: string;
}

export interface KnowledgeSearchChunk extends BaseStreamChunk {
  type: 'knowledge_search';
  content?: string;
}

export interface KnowledgeRerankChunk extends BaseStreamChunk {
  type: 'knowledge_rerank';
  content?: string;
}

export interface KnowledgeResultChunk extends BaseStreamChunk {
  type: 'knowledge_result';
  content?: string;
}

export interface KnowledgeEndChunk extends BaseStreamChunk {
  type: 'knowledge_end';
  content?: string;
}

// Tool progress and status chunk interfaces
export interface ToolProgressChunk extends BaseStreamChunk {
  type: 'tool_progress';
  tool_name: string;
  tool_call_id: string;
  progress_message?: string;
  progress_percentage?: number;
}

export interface ToolStatusChunk extends BaseStreamChunk {
  type: 'tool_status';
  tool_name: string;
  tool_call_id: string;
  status_message?: string;
}

// Sub-agent status chunk interfaces
export interface SubAgentStatusChunk extends BaseStreamChunk {
  type: 'sub_agent_status';
  agent_name: string;
  status_message?: string;
}

// REMOVED: Legacy chunk interfaces that don't match new backend structure
// (These will be gradually replaced)

// UPDATED: Main StreamChunk union type
export type StreamChunk =
  | ContentChunk
  | ToolStartChunk
  | ToolEndChunk
  | ErrorChunk
  | StreamStartChunk
  | StreamEndChunk
  | PlanningStartChunk
  | PlanningDataChunk
  | PlanningResultChunk
  | PlanningEndChunk
  | ThinkingStartChunk
  | ThinkingDataChunk
  | ThinkingResultChunk
  | ThinkingEndChunk
  | ReflectionStartChunk
  | ReflectionCritiqueDataChunk
  | ReflectionRefinementDataChunk
  | ReflectionResultChunk
  | ReflectionEndChunk
  | SubAgentStartChunk
  | SubAgentStepChunk
  | SubAgentEndChunk
  | SubAgentFinalResponseChunk
  | StatusChunk
  | SystemChunk
  | KnowledgeStartChunk
  | KnowledgeSearchChunk
  | KnowledgeRerankChunk
  | KnowledgeResultChunk
  | KnowledgeEndChunk
  | ToolProgressChunk
  | ToolStatusChunk
  | SubAgentStatusChunk;

// Utility functions to extract data from execution_context
export function getAgentName(chunk: BaseStreamChunk): string {
  return chunk.agent_name;
}

export function getConversationId(chunk: BaseStreamChunk): string {
  return chunk.conversation_id;
}

export function getMessageId(chunk: BaseStreamChunk): string {
  return chunk.message_id;
}

export function getCallId(chunk: BaseStreamChunk): string {
  return chunk.call_id;
}

export function getRunId(chunk: BaseStreamChunk): string {
  return chunk.call_id; // Assuming run_id is the same as call_id
}

// Additional utility types
export type CallResultStatus = 
  | 'success'
  | 'error';

export interface StructuredCallResult {
  status: CallResultStatus;
  message?: string;
}

export interface CallTrackingData {
  call_id: string;
  call_type: string;
  status: 'started' | 'completed' | 'error';
  start_time: string;
  end_time?: string;
  duration_ms?: number;
  result_status?: CallResultStatus;
  result_data?: Record<string, any>;
  result_message?: string;
  result_summary?: string;
  error_summary?: string;
  
  // Context
  conversation_id?: string;
  message_id?: string;
  run_id?: string;
  agent_name?: string;
  agent_depth?: number;
  execution_level?: 'master_agent' | 'sub_agent' | 'standard_tool';
  
  // Tool specific
  tool_name?: string;
  llm_tool_call_id?: string;
} 