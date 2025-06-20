import { ref, reactive } from 'vue';
import type { ToolCall } from '@/types/api/request-response';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';

// --- Type Definitions (Moved from ChatInterface.vue) ---
// It's often good practice to move shared interfaces to a dedicated types file (e.g., src/types/chat.ts or augment api.ts)
// but for now, we'll keep them here for simplicity during refactoring.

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
  isRetryMessage?: boolean;
  id: string;
  timestamp: number;
  tool_calls?: ToolCall[]; // Updated to use enriched OpenAI format
  // **UNIFIED**: UnifiedTimelineEvent system - the only timeline system
  unifiedEvents?: UnifiedTimelineEvent[];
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
