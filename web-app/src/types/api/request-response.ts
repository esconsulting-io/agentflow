/**
 * Core API Request/Response Types
 * 
 * Basic request and response types for API communication.
 * These are the foundational types used for agent/tool interactions.
 */

// === BASIC API TYPES ===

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

// Updated to match our standardized enriched OpenAI format
export interface ToolCall {
  id: string
  type: string
  function: {
    name: string
    arguments: string
  }
  // Optional enriched context fields (added by enrich_tool_calls)
  _context?: {
    conversation_id?: string
    message_id?: string
    agent_call_id?: string
    parent_call_id?: string
    execution_level?: string
    tool_type?: 'regular' | 'sub_agent'
    batch_id?: string
    [key: string]: any
  }
}

// === EXTENDED TOOL CALL TYPES ===

// For components that need to work with enriched tool calls
export interface EnrichedToolCall extends ToolCall {
  _context: NonNullable<ToolCall['_context']>
}

// Helper type for accessing tool call data consistently
export interface ToolCallData {
  id: string
  name: string
  arguments: Record<string, any> | string
  context?: ToolCall['_context']
  toolType?: 'regular' | 'sub_agent'
}

// === EXISTING TYPES ===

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

// === EXECUTION CONTEXT ===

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

// === CALL TRACKING ===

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

// === UTILITY FUNCTIONS ===

export function getAgentName(context: ExecutionContext): string {
  return context.agent_name;
}

export function getConversationId(context: ExecutionContext): string {
  return context.conversation_id;
}

export function getMessageId(context: ExecutionContext): string {
  return context.message_id;
}

export function getCallId(context: ExecutionContext): string {
  return context.call_id;
}

export function getRunId(context: ExecutionContext): string {
  return context.run_id;
}

// === TOOL CALL UTILITIES ===

/**
 * Extract tool call data from enriched OpenAI format
 */
export function extractToolCallData(toolCall: ToolCall): ToolCallData {
  let parsedArguments: Record<string, any> | string = toolCall.function.arguments;
  
  // Try to parse arguments if they're a JSON string
  if (typeof parsedArguments === 'string') {
    try {
      parsedArguments = JSON.parse(parsedArguments);
    } catch {
      // Keep as string if parsing fails
    }
  }
  
  return {
    id: toolCall.id,
    name: toolCall.function.name,
    arguments: parsedArguments,
    context: toolCall._context,
    toolType: toolCall._context?.tool_type || 'regular'
  };
}

/**
 * Check if a tool call is a sub-agent call
 */
export function isSubAgentCall(toolCall: ToolCall): boolean {
  return toolCall._context?.tool_type === 'sub_agent';
}

/**
 * Get tool call ID for use as component key
 */
export function getToolCallKey(toolCall: ToolCall): string {
  return toolCall.id;
}