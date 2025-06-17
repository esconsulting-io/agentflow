import { ref, reactive, type Ref, type UnwrapNestedRefs } from 'vue';
import { useToolStore } from '@/stores/tools'; 
import type { Message, DisplayToolResponse, GroupedToolResponse, IndicatorState } from './useChatState';
import type { UnifiedMessage, UnifiedTimelineEvent } from '@/types/unifiedEvents';
import type { StreamChunk } from '@/types/api/universal-types';
import type { ToolCall } from '@/types/api/request-response';
import { isSubAgentCall } from '@/types/api/request-response';
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import { useUnifiedStream } from '@/composables/useUnifiedStream';

// Icons 
import {
  BeakerIcon,
  SparklesIcon,
  CpuChipIcon,
  MagnifyingGlassIcon
} from '@heroicons/vue/24/outline';

interface UseChatApiAndStreamOptions {
  messages: Ref<Message[]>;
  isLoading: Ref<boolean>;
  isRetrying: Ref<boolean>;
  indicatorState: IndicatorState;
}

// *** UNIFIED ICON SYSTEM - Replaces 20+ lines of hardcoded mappings ***
const { getToolDisplayConfig } = useUniversalDisplay();

const getIconComponent = (iconName: string | null | undefined) => {
    const config = getToolDisplayConfig({
        icon: iconName,
        itemType: iconName?.includes('agent') ? 'agent' : 'tool'
    });
    return config.iconComponent;
};

// *** Helper function to compute grouped responses ***
function computeGroupedTools(
  toolResponses: DisplayToolResponse[] | undefined,
  timelines: Record<string, {
    events: Array<UnifiedTimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>
): GroupedToolResponse[] {
  if (!toolResponses || toolResponses.length === 0) return [];

  // Top-level calls are those that have no parent_tool_call_id.
  // Include both master-agent standard tools and sub-agent invocations so that
  // the UI can render a container for sub-agent timelines.
  const topLevel = toolResponses.filter(tr => !tr.parent_tool_call_id);
  if (topLevel.length === 0) return [];

  // Build map keyed by batch id (or unique per call)
  const byBatch: Record<string, DisplayToolResponse[]> = {};
  for (const tr of topLevel) {
    const key = tr.tool_request_batch_id ?? `single_${tr.tool_call_id}`;
    (byBatch[key] ||= []).push(tr);
  }

  const groups: GroupedToolResponse[] = [];

  Object.entries(byBatch).forEach(([batchKey, calls]) => {
    const first = calls[0];
    
    // Determine if this is a sub-agent call
    const isSubAgent = first.enrichedToolCall ? 
      isSubAgentCall(first.enrichedToolCall) : 
      first.execution_context?.execution_level === 'sub_agent';

    if (isSubAgent) {
      const nestedCount = first.tool_call_id && timelines[first.tool_call_id]?.events?.filter(e => e.execution.type === 'tool').length || 0;
      groups.push({
        id: first.tool_call_id || batchKey,
        type: 'sub_agent',
        name: first.name || 'Sub-Agent',
        icon: first.icon || 'sub_agent_icon',
        status: (first.status ?? 'processing') as GroupedToolResponse['status'],
        count: 1,
        calls: [],
        subAgentCall: first,
        nestedToolCallCount: nestedCount,
        enrichedToolCalls: first.enrichedToolCall ? [first.enrichedToolCall] : undefined
      });
    } else {
      // Determine group status
      const statuses = new Set(calls.map(c => (c.status ?? 'processing') === 'pending' ? 'processing' : (c.status ?? 'processing')));
      let status: GroupedToolResponse['status'] = 'processing';
      if (statuses.has('error')) status = statuses.size > 1 ? 'mixed' : 'error';
      else if (statuses.has('processing')) status = statuses.has('completed') ? 'mixed' : 'processing';
      else status = 'completed';

      groups.push({
        id: batchKey,
        type: 'tool',
        name: first.name || 'Tool',
        icon: first.icon || null,
        status,
        count: calls.length,
        calls,
        enrichedToolCalls: calls.map(c => c.enrichedToolCall).filter(Boolean) as ToolCall[]
      } as GroupedToolResponse);
    }
  });

  return groups;
}

// Export for unit tests
export { computeGroupedTools };

// --- UNIFIED Stream Processing Logic (legacy conversion removed) ---

export function useChatApiAndStream({
  messages,
  isLoading,
  isRetrying,
  indicatorState,
}: UseChatApiAndStreamOptions) {
  
  const toolStore = useToolStore(); // Get store instance

  // --- These refs are part of indicator update logic, keep them if setIndicator stays here ---
  const pendingIndicatorTimeoutId = ref<ReturnType<typeof setTimeout> | null>(null);
  
  // --- Backend-Driven State Management ---
  const retryCount = ref(0);
  const hasFinalContentStarted = ref(false);
  const activePrimaryToolCalls = new Set<string>();

  // --- Constants moved from ChatInterface ---
  const MAX_BUFFER_SIZE = 10 * 1024 * 1024; // Increased to 10MB for very long conversations
  const BUFFER_WARNING_SIZE = 5 * 1024 * 1024; // Warn at 5MB

  // --- Simplified Indicator Logic - Backend-Driven ---
  const setIndicator = (activityName: string | null, icon: string | null = null) => {
    if (!activityName) { // Clearing the indicator
      indicatorState.activity = null;
      indicatorState.name = null;
      indicatorState.iconComponent = null;
      console.log('→ Cleared indicator');
      return;
    }

    // Determine the icon component
    let iconComponent = null;
    if (icon) {
      iconComponent = getIconComponent(icon);
    } else {
      // Simple icon mapping based on activity name
      if (activityName.includes('Thinking') || activityName.includes('thinking')) {
        iconComponent = SparklesIcon;
      } else if (activityName.includes('Planning') || activityName.includes('planning')) {
        iconComponent = SparklesIcon;
      } else if (activityName.includes('Reflection') || activityName.includes('reflection')) {
        iconComponent = SparklesIcon;
      } else if (activityName.toLowerCase().includes('agent')) {
        iconComponent = CpuChipIcon;
      } else if (activityName.toLowerCase().includes('knowledge') || activityName.toLowerCase().includes('search')) {
        iconComponent = MagnifyingGlassIcon;
      } else {
        iconComponent = BeakerIcon;
      }
    }

    indicatorState.activity = activityName;
    indicatorState.name = activityName;
    indicatorState.iconComponent = iconComponent;
    
    console.log('→ Set indicator:', { name: activityName, icon, iconComponent: iconComponent?.name });
  };

  // Backend controls all status updates - no hardcoded freeze needed

  // Initialize unified stream processor
  const { processChunk, setStatusCallback } = useUnifiedStream();
  
  // Connect status indicator to unified processor
  setStatusCallback((name: string | null, icon?: string) => {
    setIndicator(name, icon)
  });

  // --- UNIFIED Stream Processing Logic - Updated for New Event Structure ---
  const handleStreamChunk = (data: any, targetMessage: Message) => {
      // Debug: Log the actual chunk format we're receiving
      console.log('[DEBUG] Raw chunk received:', data);
      
      // Ensure message has unified events array
      if (!targetMessage.unifiedEvents) {
        targetMessage.unifiedEvents = [];
      }

      // Create UnifiedMessage interface directly from the target message
      const unifiedMessage: UnifiedMessage = {
        id: targetMessage.id,
        role: targetMessage.role,
        content: targetMessage.content,
        timestamp: targetMessage.timestamp,
        events: targetMessage.unifiedEvents,
        isStreaming: true
      };

      // Process chunk with unified system - handles both new and legacy formats
      processChunk(data, unifiedMessage);

      // Update the target message with any changes from unified processing
      targetMessage.content = unifiedMessage.content;
      targetMessage.unifiedEvents = unifiedMessage.events;
      
      console.log('[DEBUG] Updated message after chunk processing:', {
        contentLength: targetMessage.content?.length || 0,
        eventsCount: targetMessage.unifiedEvents?.length || 0
      });
  };

  const processBuffer = (buffer: string, assistantMessage: Message): string => {
      let boundaryIndex;
      while ((boundaryIndex = buffer.indexOf('\n\n')) >= 0) {
          const messageString = buffer.substring(0, boundaryIndex).trim();
          buffer = buffer.substring(boundaryIndex + 2);
          const lines = messageString.split('\n').filter(line => line.trim().startsWith('data:'));
          for (const line of lines) {
              const jsonData = line.substring(5).trim();
              if (!jsonData) continue; // Only skip empty data
              
              try {
                  console.log('[DEBUG] Attempting to parse chunk:', jsonData.substring(0, 100) + (jsonData.length > 100 ? '...' : ''));
                  
                  const data = JSON.parse(jsonData); // Remove strict validation, let JSON.parse handle it
                  handleStreamChunk(data, assistantMessage); // Call local handler
              } catch (e: any) {
                   console.error('[API Stream] Error parsing chunk:', e.message);
                   console.error('[API Stream] Raw chunk data:', jsonData.substring(0, 200));
              }
          }
      }
      return buffer;
  };

  // --- Main API Call Logic --- MODIFIED SIGNATURE AND LOGIC
  const sendMessage = async (userMessageContent: string, assistantMessageId: string) => {
      // userMessageContent is now passed as a parameter
      if (!userMessageContent.trim()) return; // Still good to check

      hasFinalContentStarted.value = false;
      
      const currentMessagesCount = messages.value.length;
      // History should be messages up to the new user message and its assistant placeholder.
      // Since ChatInterface adds [User, AssistantPlaceholder], history is up to currentMessagesCount - 2.
      const historyForBackend = messages.value.slice(0, currentMessagesCount > 1 ? currentMessagesCount - 2 : 0).map(msg => ({ 
          role: msg.role, 
          content: msg.content,
          tool_calls: msg.tool_calls || undefined 
      }));
      
      retryCount.value = 0; // Reset retry count for new message

      const fetchWithRetry = async () => {
          let assistantMessageReactive: Message | undefined = messages.value.find(m => m.id === assistantMessageId);

          if (!assistantMessageReactive) {
            console.error(`🔴 Critical Error: Assistant placeholder with ID ${assistantMessageId} not found.`);
            isLoading.value = false; // Stop loading as we can't proceed
            return;
          }
          // Ensure it's reactive if found (though it should be if from a ref array)
          assistantMessageReactive = reactive(assistantMessageReactive as Message); 

          try {
              isRetrying.value = retryCount.value > 0;

              const payloadForBackend = {
                  message: userMessageContent, // Use passed parameter
                  history: historyForBackend, 
                  stream: toolStore.streamingEnabled, 
                  enabled_tools: toolStore.getSelectedTools() 
              };
              console.log('[DEBUG] Payload being sent to backend:', JSON.stringify(payloadForBackend, null, 2));

              // Use extended timeout for all requests since agents can call any tool including deep_research
              const requestTimeout = 1800000; // 30 minutes timeout for all requests
              console.log(`[DEBUG] Using extended ${requestTimeout/1000}s timeout for all requests`);

              const response = await fetch('/api/chat', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify(payloadForBackend),
                  signal: AbortSignal.timeout(requestTimeout)
              });

              console.log('[DEBUG] Response received:', {
                  status: response.status,
                  ok: response.ok,
                  headers: Object.fromEntries(response.headers.entries()),
                  body: response.body ? 'Has body' : 'No body'
              });

              if (!response.ok) {
                  // If fetch fails hard, remove the placeholder assistant message before error/retry
                  const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageId);
                  if (placeholderIndex > -1) {
                      messages.value.splice(placeholderIndex, 1);
                  }
                  const errorData = await response.json().catch(() => ({ detail: 'Failed to fetch response' }));
                  throw new Error(errorData.detail || `HTTP error! status: ${response.status}`);
              }

              console.log('[DEBUG] Checking streaming enabled:', toolStore.streamingEnabled);
              if (toolStore.streamingEnabled) {
                  console.log('[DEBUG] Entering streaming branch');
                  const reader = response.body?.getReader();
                  if (!reader) { // Handle error if reader is null
                    const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageId);
                    if (placeholderIndex > -1) messages.value.splice(placeholderIndex, 1);
                    throw new Error('Response body reader is null, cannot process stream.');
                  }
                  const decoder = new TextDecoder();
                  let buffer = '';

                  while (true) { // Stream reading loop
                      try {
                          const { done, value } = await reader.read();
                          if (done) {
                              if (buffer.trim()) { // Process remaining buffer
                                  const lastBoundary = buffer.lastIndexOf('\n\n');
                                  buffer = processBuffer(buffer.substring(0, lastBoundary >= 0 ? lastBoundary : undefined), assistantMessageReactive);
                              }
                              if (!hasFinalContentStarted.value && indicatorState.name !== null && activePrimaryToolCalls.size === 0) { // If a tool was active but no content came after
                                  setIndicator(null, null); 
                              }
                              break; // Exit stream reading loop
                          }
                          // Dynamic buffer management for very long conversations
                          if (buffer.length > BUFFER_WARNING_SIZE) {
                              console.warn(`[API Stream] Buffer approaching limit: ${(buffer.length / 1024 / 1024).toFixed(1)}MB of ${MAX_BUFFER_SIZE / 1024 / 1024}MB`);
                          }
                          
                          if (buffer.length > MAX_BUFFER_SIZE) { // Buffer overflow protection
                              console.error("[API Stream] Buffer size limit exceeded. Processing accumulated data..."); 
                              // Process what we have before clearing
                              buffer = processBuffer(buffer, assistantMessageReactive);
                              // If still too large after processing, we need to truncate
                              if (buffer.length > MAX_BUFFER_SIZE * 0.8) { // Keep some safety margin
                                  console.error("[API Stream] Critical: Buffer still too large after processing. Conversation may be truncated.");
                                  buffer = buffer.substring(0, MAX_BUFFER_SIZE * 0.5); // Keep first half
                                  assistantMessageReactive.content += '\n\n[Warning: Very long response was partially truncated]';
                              }
                          }
                          buffer += decoder.decode(value, { stream: true });
                          buffer = processBuffer(buffer, assistantMessageReactive);
                      } catch (streamReadError) { // Catch errors during reader.read() or processing
                           console.error('[API Stream] Error reading or processing stream chunk:', streamReadError);
                           assistantMessageReactive.content = '[Error: Connection issue while streaming data]';
                           assistantMessageReactive.role = 'error';
                           break; // Exit stream reading loop
                      }
                  }
              } else { // Non-streaming response
                  console.log('[DEBUG] Entering non-streaming branch');
                  const chunks: any[] = await response.json(); // Now expects array of chunks
                  console.log('[DEBUG] Non-streaming response chunks:', chunks);

                  // Process each chunk through the unified system - same as streaming
                  const unifiedMessage: UnifiedMessage = {
                    id: assistantMessageReactive.id,
                    role: assistantMessageReactive.role,
                    content: assistantMessageReactive.content,
                    timestamp: assistantMessageReactive.timestamp,
                    events: assistantMessageReactive.unifiedEvents || [],
                    isStreaming: false // Non-streaming response is complete
                  };
                  
                  // Process all chunks at once - same logic as streaming
                  for (const chunk of chunks) {
                    handleStreamChunk(chunk, assistantMessageReactive);
                  }
              }
          } catch (error) {
              console.error('[API Stream] Error during fetch or processing:', error);
              assistantMessageReactive.content = '[Error: Connection issue while fetching data]';
              assistantMessageReactive.role = 'error';
          } finally {
              isLoading.value = false;
          }
      };

      fetchWithRetry();
  };

  const prettyPrint = (data: any) => {
    try {
      if (typeof data === 'string') {
        try {
          // Try parsing to see if it's a JSON string
          const parsed = JSON.parse(data);
          return JSON.stringify(parsed, null, 2);
        } catch {
          // Not a JSON string, return as is
          return data;
        }
      }
      return JSON.stringify(data, null, 2);
    } catch (error) {
      console.error('Error pretty-printing data:', error);
      return String(data);
    }
  };

  const clearPendingIndicator = () => {
    if (pendingIndicatorTimeoutId.value) {
      clearTimeout(pendingIndicatorTimeoutId.value);
      pendingIndicatorTimeoutId.value = null;
    }
  };

  return {
    hasFinalContentStarted,
    sendMessage,
    prettyPrint,
    clearPendingIndicator,
    setIndicator,
  };
}
