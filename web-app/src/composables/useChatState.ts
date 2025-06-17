import { ref, reactive } from 'vue';
import type { StreamChunk } from '@/types/api/universal-types';
import type { ToolResponse as ApiToolResponse, ExecutionContext, ToolCall } from '@/types/api/request-response';
import type { ToolProgressState } from '@/types/api/progress-types';
// Legacy content parser types removed - using UnifiedTimelineEvent system instead
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';

// --- Type Definitions (Moved from ChatInterface.vue) ---
// It's often good practice to move shared interfaces to a dedicated types file (e.g., src/types/chat.ts or augment api.ts)
// but for now, we'll keep them here for simplicity during refactoring.

export interface DisplayToolResponse extends ApiToolResponse {
  parent_tool_call_id?: string | null;
  execution_id?: string | null;
  sub_agent_context?: string | null;
  status?: 'processing' | 'completed' | 'error' | 'pending';
  accumulatedContent?: string;
  execution_context?: ExecutionContext | null;
  nestedToolResponses?: DisplayToolResponse[];
  tool_call_id?: string | null;
  arguments?: any;
  retryCount?: number;
  icon?: string | null;
  result: any;
  name: string;
  timestamp_start?: number;
  timestamp_end?: number;
  error_type?: string;
  tool_request_batch_id?: string | null;
  progress?: ToolProgressState;
  
  // Support for enriched tool call data
  enrichedToolCall?: ToolCall;
}

// Define the structure for reflection details that will be added to a message
export interface ReflectionDetails {
  isReflecting: boolean;
  attempts: number;
  maxAttempts?: number;
  steps: Array<{ 
    type: 'assessment' | 'refinement_start' | 'refinement_end' | 'error' | 'reflection_end' | 'phase_start' | 'attempt_start' | 'max_attempts' | 'phase_end' | 'refinement_attempt_start' | 'refinement_attempt_end'; 
    summary?: string; 
    is_adequate?: boolean; 
    content?: string; // For refined content if stored here directly
    status?: string; // For reflection_end status
    outcome?: string; // For max_attempts and phase_end outcomes
  }>;
  finalStatus?: 'approved' | 'max_attempts_reached' | 'error_assessment' | 'error_processing' | 'skipped_no_assessment' | 'skipped_no_critique'; // from ReflectionEndChunk
}

// Data for a single tool call, used within unified timeline events.
export interface DisplayableToolCallData {
  tool_call_id: string;
  name: string;
  arguments: Record<string, any> | string; 
  status: 'processing' | 'completed' | 'error';
  result?: any | null; 
  error?: ToolError | string | null; // Properly typed error structure
  timestamp_start: number; 
  timestamp_end?: number | null; 
  icon?: string | null;
  execution_context: ExecutionContext; 
  tool_request_batch_id?: string | null;
  
  // Support for enriched tool call format
  toolType?: 'regular' | 'sub_agent';
  enrichedToolCall?: ToolCall;
}

// LEGACY TYPES REMOVED - Use UnifiedTimelineEvent instead

// Properly structured error type for tools and processing
export interface ToolError {
  message: string;
  type: 'execution_error' | 'timeout_error' | 'validation_error' | 'network_error' | 'unknown_error';
  details?: Record<string, any>;
  timestamp?: number;
  tool_name?: string;
  tool_call_id?: string;
}

export interface Message {
  role: 'user' | 'assistant' | 'system' | 'error';
  content: string;
  toolResponses?: DisplayToolResponse[];
  isRetryMessage?: boolean;
  id: string;
  timestamp: number;
  tool_calls?: ToolCall[]; // Updated to use enriched OpenAI format
  // Timeline metadata for chronological reconstruction
  timelineEvents?: Array<{
    sequence_id: number;
    timestamp: number;
    chunk_type: string;
    phase?: string;
    attempt_number?: number;
    response_status?: string;
    is_final?: boolean;
    data?: any;
  }>;
  // Persisted Sub-Agent Timelines for this specific message
  subAgentTimelines?: Record<string, {
    events: Array<UnifiedTimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>;
  // **UNIFIED**: UnifiedTimelineEvent system - replaces legacy displayableEvents
  unifiedEvents?: UnifiedTimelineEvent[];
}

export interface GroupedToolResponse {
  id: string;
  type: 'tool' | 'sub_agent';
  name: string;
  icon: string | null;
  status: 'processing' | 'completed' | 'error' | 'mixed';
  count: number;
  calls: DisplayToolResponse[];
  subAgentCall?: DisplayToolResponse;
  nestedToolCallCount?: number;
  subAgentContent?: string;
  
  // Support for enriched tool call data
  enrichedToolCalls?: ToolCall[];
}

// +++ NEW: Define IndicatorState interface +++
export interface IndicatorState {
  name: string | null;
  iconComponent: any | null; // Vue component instance or null
      activity: string | null; // Activity indicator text
}

// --- Composable Function ---
export function useChatState() {
  const messages = ref<Message[]>([]);
  const newMessage = ref('');
  const isLoading = ref(false);
  const isRetrying = ref(false); // Keep retry status here if needed by indicator/input disabling

  // +++ ADDED indicatorState +++
  const indicatorState = reactive<IndicatorState>({
    name: null,
    iconComponent: null,
    activity: null,
  });

  const isFullScreen = ref(false);
  const error = ref<any>(null);
  const currentMessageId = ref<string | null>(null);
  const activeCallId = ref<string | null>(null);

  // Helper function to clear reactive objects by removing their keys (used on submit)
  // Could be moved to a utils file later if desired
  const clearReactiveObject = (obj: Record<string, any>) => {
    // Avoid importing toRaw here if possible, direct key deletion works on proxies
    for (const key in obj) {
      if (Object.prototype.hasOwnProperty.call(obj, key)) {
        delete obj[key];
      }
    }
  };


  return {
    messages,
    newMessage,
    isLoading,
    isRetrying,
    clearReactiveObject, // Expose helper if needed elsewhere initially
    // +++ EXPOSE new states +++
    indicatorState,
    isFullScreen,
    error,
    currentMessageId,
    activeCallId
  };
}
