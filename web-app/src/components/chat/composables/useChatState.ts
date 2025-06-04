import { ref, reactive } from 'vue';
import type { StreamChunk, ToolResponse as ApiToolResponse, AgentResponse, ExecutionContext } from '@/types/api'; // Keep type imports needed for Message/DisplayToolResponse
import type { PlanResult, ThinkingResult, ReflectionResult, CognitivePhaseError, TimelineEvent } from './useToolStateandLogic';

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

export interface Message {
  role: 'user' | 'assistant' | 'system' | 'error';
  content: string;
  toolResponses?: DisplayToolResponse[];
  isRetryMessage?: boolean;
  groupedToolResponses?: GroupedToolResponse[];
  id: string;
  timestamp: number;
  planDetails?: {
    text: string;
    isExpanded: boolean;
    error?: string | { message: string; type?: string; details?: any } | null;
    status: 'completed' | 'error' | 'pending';
    timestamp?: number;
    result?: {
      requires_plan: boolean;
      thoughts: string;
      plan_steps: string[];
      error?: string | null;
    };
  };
  thinkingDetails?: {
    text: string;
    isExpanded: boolean;
    error?: string | { message: string; type?: string; details?: any } | null;
    status: 'completed' | 'error' | 'pending';
    timestamp?: number;
    result?: {
      thoughts: string;
      error?: string | null;
    };
  };
  reflectionDetails?: {
    isExpanded: boolean;
    error?: string | { message: string; type?: string; details?: any } | null;
    status: 'completed' | 'error' | 'pending';
    timestamp?: number;
    critiqueText: string;
    refinementText: string;
    result?: {
      is_adequate: boolean;
      critique?: string | null;
      refined_response?: string | null;
      error?: string | null;
    };
  };
  tool_calls?: any[]; // For backend compatibility if needed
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
    events: Array<TimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>;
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
}

// +++ NEW: Define IndicatorState interface +++
export interface IndicatorState {
  name: string | null;
  iconComponent: any | null; // Vue component instance or null
  activity: StreamChunk['type'] | string | null; // Use the union of all possible 'type' strings from StreamChunk
}

// --- Composable Function ---
export function useChatState() {
  const messages = ref<Message[]>([]);
  const newMessage = ref('');
  const isLoading = ref(false);
  const isRetrying = ref(false); // Keep retry status here if needed by indicator/input disabling

  // +++ ADDED thinkingState, plannerState, indicatorState +++
  const thinkingState = reactive({
    isActive: false,
    accumulatedText: "",
    error: null as string | null,
    summary: null as string | null, 
    call_id: null as string | null,
  });

  const plannerState = reactive({
    isPlanning: false,
    accumulatedPlanText: "",
    error: null as string | { message: string; type?: string; details?: any } | null,
    // If MasterAgent itself has detailed planning steps/thoughts, they could be here
    // summary: null as string | null,
    // thoughts: null as string | null,
    // plan: [] as string[],
  });

  const reflectionState = reactive({
    isReflecting: false,
    accumulatedCritiqueText: "",
    accumulatedRefinementText: "",
    error: null as string | { message: string; type?: string; details?: any } | null,
  });

  const indicatorState = reactive<IndicatorState>({
    name: null,
    iconComponent: null,
    activity: null,
  });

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
    thinkingState,
    plannerState,
    reflectionState,
    indicatorState,
  };
}
