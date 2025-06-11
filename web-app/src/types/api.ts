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
  tool_call_id?: string; // Added: backend sets this on chunks from tools
  tool_name?: string; // Added: backend may set this on chunks from tools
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

export interface ToolProgressChunk extends BaseStreamChunk {
  type: 'tool_progress';
  tool_call_id: string;
  content: string; // The progress message  
  agent_metadata: {
    phase: string;                     // Unique phase identifier ("planning", "search_1", "analysis")
    phase_name: string;                // Human-readable phase name ("Planning", "Web Search", "Gap Analysis")
    status: PhaseStatus;               // Universal status using enum
    visual: VisualTreatment;           // Visual treatment for frontend
    progress_metadata: {               // Optional metadata from the tool
      iteration?: number;              // For iterative phases (1, 2, 3...)
      total_iterations?: number;       // Total expected iterations
      duration_ms?: number;            // Phase duration (set on completion)
      progress_percent?: number;       // Optional progress indicator
      error?: string;                  // Error details if status is 'failed'
      [key: string]: any;             // Allow additional metadata
    };
  };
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

// NEW: Agent response final chunk for master agents
export interface AgentResponseFinalChunk extends BaseStreamChunk {
  type: 'agent_response_final';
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

// Research chunk interfaces
export interface ResearchStartChunk extends BaseStreamChunk {
  type: 'research_start';
  research_query: string;
  max_iterations: number;
  enabled_phases: {
    planning: boolean;
    thinking: boolean;
    reflection: boolean;
  };
}

export interface ResearchIterationChunk extends BaseStreamChunk {
  type: 'research_iteration_start' | 'research_iteration_end';
  iteration_number: number;
  max_iterations: number;
  iteration_status?: 'starting' | 'completed' | 'continuing';
}

export interface ResearchProgressChunk extends BaseStreamChunk {
  type: 'research_query_generation' | 'research_search_execution' | 'research_analysis' | 'research_synthesis';
  content: string;
  iteration_number?: number;
  phase?: 'planning' | 'thinking' | 'reflection' | 'search' | 'synthesis';
}

export interface ResearchPhaseChunk extends BaseStreamChunk {
  type: 'research_planning_start' | 'research_planning_end' | 
        'research_thinking_start' | 'research_thinking_end' |
        'research_reflection_start' | 'research_reflection_end';
  phase: 'planning' | 'thinking' | 'reflection';
  iteration_number?: number;
}

export interface ResearchPhaseDataChunk extends BaseStreamChunk {
  type: 'research_planning_data' | 'research_thinking_data' | 'research_reflection_data';
  content: string;
  phase: 'planning' | 'thinking' | 'reflection';
  iteration_number?: number;
}

export interface ResearchCompletionCheckChunk extends BaseStreamChunk {
  type: 'research_completion_check';
  content: string;
  quality_score?: number;
  is_complete?: boolean;
  iteration_number?: number;
}

export interface ResearchEndChunk extends BaseStreamChunk {
  type: 'research_end';
  research_outcome: {
    summary: string;
    detailed_findings: string[];
    sources: any[];
    citations: string[];
    confidence_score: number;
    iterations_used: number;
    search_queries_tried: string[];
    knowledge_gaps_identified: string[];
    research_metadata: Record<string, any>;
  };
}

// REMOVED: Legacy chunk interfaces that don't match new backend structure
// (These will be gradually replaced)

// UPDATED: Main StreamChunk union type
export type StreamChunk =
  | ContentChunk
  | ToolStartChunk
  | ToolEndChunk
  | ToolProgressChunk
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
  | AgentResponseFinalChunk
  | StatusChunk
  | SystemChunk
  | ResearchStartChunk
  | ResearchIterationChunk
  | ResearchProgressChunk
  | ResearchPhaseChunk
  | ResearchPhaseDataChunk
  | ResearchCompletionCheckChunk
  | ResearchEndChunk;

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

// Universal Tool Progress Enums
export type PhaseStatus = 'pending' | 'running' | 'completed' | 'failed' | 'cancelled' | 'skipped';
export type VisualTreatment = 'neutral' | 'success' | 'error' | 'active' | 'warning' | 'info';

// Tool Progress Display Types
export interface ToolPhase {
  phase: string;                           // Unique phase identifier
  phase_name: string;                      // Human-readable phase name
  status: PhaseStatus;                     // Universal status using enum
  visual: VisualTreatment;                 // Visual treatment for frontend
  message: string;                         // Current status message
  duration_ms?: number;                    // Phase duration (when completed)
  timestamp: number;                       // When this phase was last updated
  metadata: {
    iteration?: number;
    total_iterations?: number;
    progress_percent?: number;
    error?: string;
    [key: string]: any;
  };
}

export interface ToolProgressState {
  tool_call_id: string;
  tool_name: string;
  phases: ToolPhase[];
  is_expanded: boolean;
  current_phase?: string;                  // Currently active phase
  last_updated: number;                    // Timestamp of last progress update
}

// Enhanced ToolResponse with progress tracking
export interface EnhancedToolResponse extends ToolResponse {
  progress?: ToolProgressState;
} 