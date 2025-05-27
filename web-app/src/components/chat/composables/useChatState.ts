import { ref, reactive } from 'vue';
import type { StreamChunk, ToolResponse as ApiToolResponse, AgentResponse, ExecutionContext } from '@/types/api'; // Keep type imports needed for Message/DisplayToolResponse

// --- Type Definitions (Moved from ChatInterface.vue) ---
// It's often good practice to move shared interfaces to a dedicated types file (e.g., src/types/chat.ts or augment api.ts)
// but for now, we'll keep them here for simplicity during refactoring.

export interface DisplayToolResponse extends ApiToolResponse {
  parent_tool_call_id?: string | null;
  execution_id?: string | null;
  sub_agent_context?: string | null;
  status?: 'processing' | 'completed' | 'error';
  accumulatedContent?: string;
  execution_context?: ExecutionContext | null;
  nestedToolResponses?: DisplayToolResponse[];
  tool_call_id?: string | null;
  arguments?: any;
  retryCount?: number;
  icon?: string | null;
  result: any;
  name: string;
}

// Define the structure for reflection details that will be added to a message
export interface ReflectionDetails {
  isReflecting: boolean;
  attempts: number;
  maxAttempts?: number;
  steps: Array<{ 
    type: 'assessment' | 'refinement_start' | 'refinement_end' | 'error' | 'reflection_end'; // Added 'reflection_end'
    summary?: string; 
    is_adequate?: boolean; 
    content?: string; // For refined content if stored here directly
    status?: string; // For reflection_end status
  }>;
  finalStatus?: 'approved' | 'max_attempts_reached' | 'error_assessment' | 'error_processing' | 'skipped_no_assessment' | 'skipped_no_critique'; // from ReflectionEndChunk
}

export interface Message {
  role: 'user' | 'assistant' | 'error';
  content: string;
  toolResponses?: DisplayToolResponse[];
  isRetryMessage?: boolean;
  groupedToolResponses?: GroupedToolResponse[];
  id: string;
  planDetails?: {
    text: string;
    isExpanded: boolean;
    error?: string | { message: string; type?: string; details?: any } | null;
    status: 'completed' | 'error' | 'pending';
  };
  tool_calls?: { id: string; type: 'function'; function: { name: string; arguments: string } }[] | null;
  reflectionDetails?: ReflectionDetails;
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

// --- Composable Function ---
export function useChatState() {
  const messages = ref<Message[]>([]);
  const newMessage = ref('');
  const isLoading = ref(false);
  const isRetrying = ref(false); // Keep retry status here if needed by indicator/input disabling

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
    clearReactiveObject // Expose helper if needed elsewhere initially
  };
}
