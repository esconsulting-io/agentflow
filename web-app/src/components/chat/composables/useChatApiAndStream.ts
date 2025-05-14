import { ref, reactive, type Ref, type UnwrapNestedRefs } from 'vue';
// Import types
import type { Message, DisplayToolResponse, GroupedToolResponse } from './useChatState';
import type { 
  StreamChunk, 
  AgentResponse,
  PlannerStartChunk, 
  PlannerContentChunk, 
  PlannerErrorChunk, 
  PlannerEndChunk,
  ContentChunk,
  ToolStartChunk,
  ToolEndChunk,
  ErrorChunk
} from '@/types/api';
// Import other composables or stores if needed directly (e.g., toolStore)
import { useToolStore } from '@/stores/tools'; // Assuming toolStore is needed for fetch
// *** Import SparklesIcon ***
import { SparklesIcon } from '@heroicons/vue/24/outline'; // Or solid
// *** Import CalculatorIcon, CloudIcon, RectangleGroupIcon, BeakerIcon ***
import { CalculatorIcon, CloudIcon, RectangleGroupIcon, BeakerIcon } from '@heroicons/vue/24/solid'; // Keep relevant icons

// Define required arguments for the composable function
interface UseChatApiAndStreamOptions {
  messages: Ref<Message[]>;
  isLoading: Ref<boolean>;
  isRetrying: Ref<boolean>;
  newMessage: Ref<string>; // Needed for sending
  // *** ADD subAgentTimelines from useToolStateAndLogic ***
  subAgentTimelines: UnwrapNestedRefs<Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>>>;
  // Functions from useToolStateAndLogic
  addToolCallPlaceholder: (message: Message, chunk: StreamChunk) => void;
  updateToolResponse: (message: Message, chunk: StreamChunk) => void;
  updateSubAgentContent: (message: Message, chunk: StreamChunk) => void;
  clearToolState: () => void;
  // Optional: clearReactiveObject from useChatState if needed
  // clearOtherState?: (obj: Record<string, any>) => void;
}

const DEBUG = process.env.NODE_ENV !== 'production';
const PRIMARY_AGENT_NAME = "MasterAgent"; // Define locally or import

// *** Helper to get icon component reference ***
// (Moved this logic here as setIndicator needs it)
const getIconComponent = (iconName: string | null | undefined) => {
    switch (iconName) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return RectangleGroupIcon; // Matches ToolDisplay
        // *** Add a case for the 'thinking' icon ***
        case 'thinking': return SparklesIcon;
        default: return BeakerIcon; // Default/placeholder icon
    }
};

// *** Helper function to compute grouped responses ***
function computeGroupedTools(
  toolResponses: DisplayToolResponse[] | undefined,
  timelines: Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>> // Added timelines parameter
): GroupedToolResponse[] {
    if (!toolResponses || toolResponses.length === 0) {
      return [];
    }
    // Filter top-level responses for the primary agent
    const topLevelResponses = toolResponses.filter(
      tr => !tr.parent_tool_call_id && tr.execution_context?.agent_name === PRIMARY_AGENT_NAME
    );

    if (topLevelResponses.length === 0) return [];

    const groups: GroupedToolResponse[] = [];
    let currentToolGroup: GroupedToolResponse | null = null;

    // Grouping logic (copied/adapted from useToolStateAndLogic)
    for (const response of topLevelResponses) {
      const isSubAgent = response.execution_context?.callable_type === 'sub_agent';
      const isTool = response.execution_context?.callable_type === 'tool';

      if (isTool) {
        if (currentToolGroup && response.name === currentToolGroup.name && currentToolGroup.type === 'tool') {
          currentToolGroup.calls.push(response);
          currentToolGroup.count++;
        } else {
          currentToolGroup = {
            id: response.tool_call_id || `${response.name}_${Date.now()}_${Math.random()}`,
            type: 'tool',
            name: response.name || 'Unnamed Tool',
            icon: response.icon || null,
            status: 'processing', // Placeholder, will be recalculated
            count: 1,
            calls: [response],
            subAgentCall: undefined,
          };
          groups.push(currentToolGroup);
        }
      } else if (isSubAgent) {
         const subAgentGroup: GroupedToolResponse = {
           id: response.tool_call_id || `${response.name}_${Date.now()}_${Math.random()}`,
           type: 'sub_agent',
           name: response.name || 'Unnamed Sub-Agent',
           icon: response.icon || 'sub_agent_icon',
           status: response.status || 'processing', // Use existing status
           count: 1, // Not really applicable
           calls: [], // Not applicable
           subAgentCall: response,
           // nestedToolCallCount will be calculated below
         };
         groups.push(subAgentGroup);
         currentToolGroup = null;
      } else {
          currentToolGroup = null;
      }
    }
    // Calculate overall status for tool groups
    groups.forEach(group => {
      if (group.type === 'tool') {
          const statuses = new Set(group.calls.map(call => call.status || 'processing'));
          if (statuses.has('error')) {
              group.status = statuses.size > 1 ? 'mixed' : 'error';
          } else if (statuses.has('processing')) {
              // This case might be less relevant now as grouping happens *after* processing
              group.status = statuses.size > 1 ? 'mixed' : 'processing';
          } else if (statuses.has('completed')) {
              group.status = 'completed';
          } else {
              group.status = 'processing'; // Default if empty? Should be completed/error
          }
          if (group.calls.length > 0) {
              group.icon = group.calls[0].icon || null;
          }
      } else if (group.type === 'sub_agent') {
          // Finalize sub-agent status if still processing
          if (!group.status || group.status === 'processing') {
              // If grouping happens after completion, status should be final
              // This might need refinement based on actual subAgentCall.status
              group.status = group.subAgentCall?.status || 'completed';
          }
          // *** Calculate nestedToolCallCount ***
          if (group.subAgentCall?.tool_call_id) {
              const timeline = timelines[group.subAgentCall.tool_call_id];
              // Count only items in the timeline with type 'tool'
              group.nestedToolCallCount = timeline?.filter(event => event.type === 'tool').length || 0;
          } else {
              group.nestedToolCallCount = 0;
          }
      }
    });
    return groups;
}

export function useChatApiAndStream({
  messages,
  isLoading,
  isRetrying,
  newMessage,
  // *** Destructure subAgentTimelines ***
  subAgentTimelines,
  addToolCallPlaceholder,
  updateToolResponse,
  updateSubAgentContent,
  clearToolState,
}: UseChatApiAndStreamOptions) {

  const toolStore = useToolStore(); // Get store instance

  // --- State moved from ChatInterface ---
  const activeToolCallInfo = ref<{ name: string; iconComponent: any | null } | null>(null);
  const lastIndicatorUpdateTime = ref<number>(0);
  const pendingIndicatorTimeoutId = ref<ReturnType<typeof setTimeout> | null>(null);
  const hasFinalContentStarted = ref(false); // Tracks if final text response has begun streaming
  const retryCount = ref(0); // Tracks retries for the main API call

  // --- SIMPLIFIED plannerState ---
  const plannerState = reactive({
    isPlanning: false,
    accumulatedPlanText: "", // To store the textual plan
    error: null as string | { message: string; type?: string; details?: any } | null,
  });
  // You might want to return plannerState from this composable if the parent component needs to observe it for rendering.
  // For example: add `plannerState` to the return object at the end of this function.

  // --- Constants moved from ChatInterface ---
  const MIN_INDICATOR_DISPLAY_MS = 1000;
  const MAX_BUFFER_SIZE = 1024 * 1024;
  const MAX_RETRIES = 3;
  const RETRY_DELAYS = [1000, 3000, 5000];

  // --- Refined Indicator Logic ---
  const setIndicator = (newName: string | null, iconKeyword: string | null = null) => {
    const now = Date.now();
    const targetIconComponent = newName ? getIconComponent(iconKeyword) : null;
    // Define the target state we want to transition to
    const targetState = newName ? { name: newName, iconComponent: targetIconComponent } : null;
    const currentState = activeToolCallInfo.value;

    // Function to perform the actual state update
    const updateState = (state: { name: string; iconComponent: any | null } | null) => {
        activeToolCallInfo.value = state;
        if (state) { // Only update timestamp if setting a non-null state
             // Update timestamp only when state becomes non-null or changes content
             lastIndicatorUpdateTime.value = Date.now();
        }
        // Clear any pending timeout *after* the state is updated
        if (pendingIndicatorTimeoutId.value) {
            clearTimeout(pendingIndicatorTimeoutId.value);
            pendingIndicatorTimeoutId.value = null;
        }
    };

    // --- Decision Logic ---

    // 1. Clear any *existing* pending timeout *before* making a new decision
    //    This ensures the latest call to setIndicator takes precedence.
    if (pendingIndicatorTimeoutId.value) {
        clearTimeout(pendingIndicatorTimeoutId.value);
        pendingIndicatorTimeoutId.value = null;
    }

    // 2. Calculate time elapsed since the *current* indicator was shown
    const elapsed = currentState ? now - lastIndicatorUpdateTime.value : Infinity;
    const remainingTime = MIN_INDICATOR_DISPLAY_MS - elapsed;

    // 3. Handle the transition based on remainingTime and targetState
    if (remainingTime > 0 && currentState !== null) {
        // If minimum display time for the *current* state is NOT met:
        // Schedule the desired update (either clearing or switching) to happen later.
        pendingIndicatorTimeoutId.value = setTimeout(() => {
             updateState(targetState); // Apply the target state after the delay
        }, remainingTime);
    } else {
        // If minimum time IS met, or if there's no current state:
        // Apply the target state immediately.
        updateState(targetState);
    }
  };

  // --- Stream Processing Logic ---
  const handleStreamChunk = (data: StreamChunk, targetMessage: Message) => {
      const context = data.execution_context;

      if (data.type === 'content') {
          const contentChunk = data as ContentChunk;
          if (context?.agent_name && context.agent_name !== PRIMARY_AGENT_NAME && !plannerState.isPlanning) { // Also check not during planning
              updateSubAgentContent(targetMessage, contentChunk); // Pass contentChunk
          } else {
              // --- Handle Primary Agent Content ---
              if (!hasFinalContentStarted.value) {
                  setIndicator(null, null); // Clear indicator when content starts
                  hasFinalContentStarted.value = true;
                   DEBUG && console.log('[Stream] First primary content received, clearing indicator.');
              }
              targetMessage.content += contentChunk.content || ""; // Append content
          }
      } else if (data.type === 'tool_start') {
          const toolStartChunk = data as ToolStartChunk;
          DEBUG && console.log('[Stream] Received tool_start:', toolStartChunk);
          addToolCallPlaceholder(targetMessage, toolStartChunk);
          if (toolStartChunk.name) {
              setIndicator(`Running ${toolStartChunk.name}...`, toolStartChunk.icon ?? null);
          }
      } else if (data.type === 'tool_end') {
          const toolEndChunk = data as ToolEndChunk;
          DEBUG && console.log('[Stream] Received tool_end:', toolEndChunk);
          updateToolResponse(targetMessage, toolEndChunk);
          // If planning was active and just ended, the next phase is the main agent thinking
          // If not planning, it's just regular tool use by main agent.
          setIndicator('Thinking...', 'thinking'); 
      } else if (data.type === 'error' || data.type === 'error_chunk') { // Handle both error types
          const errorChunk = data as ErrorChunk;
          DEBUG && console.error('[Stream] Received error chunk:', errorChunk);
          // If this error is tied to a tool, updateToolResponse might handle displaying it.
          // Otherwise, or additionally, display a general error.
          updateToolResponse(targetMessage, errorChunk); 
          // targetMessage.content += `\n\nError: ${errorChunk.error.message}\n`; // Example of general display
          setIndicator('Error occurred', 'thinking'); // Or a specific error icon
      
      // Planner Chunks
      } else if (data.type === 'planner_start') {
        const plannerStartChunk = data as PlannerStartChunk;
        DEBUG && console.log("Planner phase started:", plannerStartChunk);
        setIndicator('Planning...', 'thinking');
        plannerState.isPlanning = true;
        plannerState.accumulatedPlanText = ""; // Reset
        plannerState.error = null;
        // Optionally add a placeholder message in the chat:
        // targetMessage.content = "The planning assistant is generating a plan...\n";
      } else if (data.type === 'planner_content_chunk') {
        const plannerContentChunk = data as PlannerContentChunk;
        DEBUG && console.log("Planner content chunk:", plannerContentChunk.content);
        plannerState.accumulatedPlanText += plannerContentChunk.content;
        // UI Update: Display this accumulated textual plan directly,
        // e.g., by binding a div to plannerState.accumulatedPlanText in ChatInterface.vue
        // Or, you could append it to targetMessage.content if you want it inline.
        // For example: if (targetMessage.plannerPlanDisplay) targetMessage.plannerPlanDisplay.text = plannerState.accumulatedPlanText;
      } else if (data.type === 'planner_error') {
        const plannerErrorChunk = data as PlannerErrorChunk;
        DEBUG && console.error("Planner phase error:", plannerErrorChunk.error, plannerErrorChunk.details);
        plannerState.error = typeof plannerErrorChunk.error === 'string' ? { message: plannerErrorChunk.error } : plannerErrorChunk.error;
        if (plannerErrorChunk.details && typeof plannerState.error === 'object' && plannerState.error !== null) {
            (plannerState.error as any).details = plannerErrorChunk.details;
        }
        // isPlanning might remain true until planner_end, but an error is shown.
        // Or set isPlanning to false here. Let's assume planner_end handles it.
        setIndicator('Planning Error', 'thinking'); // Or error icon
      } else if (data.type === 'planner_end') {
        const plannerEndChunk = data as PlannerEndChunk;
        DEBUG && console.log("Planner phase ended.", plannerEndChunk);
        if (plannerEndChunk.full_plan_text && !plannerState.accumulatedPlanText) { // If backend sends full plan at end
            plannerState.accumulatedPlanText = plannerEndChunk.full_plan_text;
        }
        // UI: Final display of plannerState.accumulatedPlanText (if not already live updated)
        //     or show a "Plan generated:" message.
        // The actual content from the main agent (solver) will start streaming shortly.
        plannerState.isPlanning = false; 
        if (!plannerState.error) {
          setIndicator('Thinking...', 'thinking'); // Main agent starts processing
        } else {
          setIndicator(null, null); // Clear indicator if planning errored and stops.
        }
      
      // Other Stream Control Chunks
      } else if (data.type === 'stream_start') {
          DEBUG && console.log('Stream started.');
          hasFinalContentStarted.value = false; // Reset for each new message stream
          // Ensure planner state is reset for a new message if not already.
          plannerState.isPlanning = false;
          plannerState.accumulatedPlanText = "";
          plannerState.error = null;
      } else if (data.type === 'stream_end') {
          DEBUG && console.log('Stream ended.');
          if (!hasFinalContentStarted.value && !plannerState.isPlanning && !activeToolCallInfo.value) { // More robust check
               DEBUG && console.log('[Stream] Stream ended before any primary content, planning, or tool activity. Clearing indicator.');
              setIndicator(null, null);
          }
          // Final cleanup of planner state just in case, though planner_end should handle it.
          plannerState.isPlanning = false; 
      } else if (data.type === 'turn_boundary') {
           DEBUG && console.log('[Stream] Received turn_boundary.');
          targetMessage.content += '\n\n';
      } else {
          DEBUG && console.warn("Received unknown chunk type in handleStreamChunk:", data);
      }
  };

  const processBuffer = (buffer: string, assistantMessage: Message): string => {
      let boundaryIndex;
      while ((boundaryIndex = buffer.indexOf('\n\n')) >= 0) {
          const messageString = buffer.substring(0, boundaryIndex).trim();
          buffer = buffer.substring(boundaryIndex + 2);
          const lines = messageString.split('\n').filter(line => line.trim().startsWith('data:'));
          for (const line of lines) {
              try {
                  const jsonData = line.substring(5).trim();
                  if (!jsonData || !(jsonData.startsWith('{') && jsonData.endsWith('}'))) continue;
                  const data = JSON.parse(jsonData) as StreamChunk;
                  handleStreamChunk(data, assistantMessage); // Call local handler
              } catch (e: any) {
                   DEBUG && console.error('[Stream] Error parsing chunk:', e.message, 'Raw:', line.substring(0, 100));
              }
          }
      }
      return buffer;
  };

  // --- Main API Call Logic ---
  const sendMessage = async () => {
      const userMessageContent = newMessage.value; // Get content from ref passed in
      if (!userMessageContent.trim()) return;

      // Reset state before sending
      hasFinalContentStarted.value = false;
      setIndicator('Thinking...', 'thinking');
      if (pendingIndicatorTimeoutId.value) clearTimeout(pendingIndicatorTimeoutId.value);
      pendingIndicatorTimeoutId.value = null;
      clearToolState(); // Call clear function passed from useToolStateAndLogic

      // Add user message to list (mutate messages ref passed in)
      messages.value.push({ role: 'user', content: userMessageContent });

      newMessage.value = ''; // Clear input (mutate ref passed in)
      isLoading.value = true; // Set loading state (mutate ref passed in)
      retryCount.value = 0; // Reset local retry count for this request

      // --- fetchWithRetry internal function ---
      const fetchWithRetry = async () => {
          try {
              isRetrying.value = retryCount.value > 0; // Mutate ref passed in

              const response = await fetch('/api/agent', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({
                      message: userMessageContent,
                      history: messages.value.slice(0, -1).map(msg => ({ // Use messages ref passed in
                          role: msg.role,
                          content: msg.content,
                      })),
                      stream: toolStore.streamingEnabled, // Use local toolStore
                      enabled_tools: toolStore.getSelectedTools() // Use local toolStore
                  }),
                  signal: AbortSignal.timeout(30000)
              });

              if (!response.ok) {
                  const errorData = await response.json().catch(() => ({ detail: 'Failed to fetch response' }));
                  throw new Error(errorData.detail || `HTTP error! status: ${response.status}`);
              }

              if (toolStore.streamingEnabled) { // Use local toolStore
                  const assistantMessage: Message = reactive({ role: 'assistant', content: '', toolResponses: [] });
                  messages.value.push(assistantMessage); // <<< PUSH EARLY <<<

                  const reader = response.body?.getReader();
                  if (!reader) throw new Error('Response body is null');
                  const decoder = new TextDecoder();
                  let buffer = '';

                  while (true) {
                      try {
                          const { done, value } = await reader.read();
                          if (done) {
                              if (buffer.trim()) { // Process remaining buffer
                                  const lastBoundary = buffer.lastIndexOf('\n\n');
                                  buffer = processBuffer(buffer.substring(0, lastBoundary >= 0 ? lastBoundary : undefined), assistantMessage);
                                  if(buffer.trim()) DEBUG && console.warn("Stream ended with final unprocessed buffer:", buffer.substring(0,100))
                              }
                              // *** Pass subAgentTimelines to computeGroupedTools ***
                              assistantMessage.groupedToolResponses = computeGroupedTools(
                                  assistantMessage.toolResponses,
                                  subAgentTimelines // Pass reactive state directly
                              );
                              break;
                          }
                          if (buffer.length > MAX_BUFFER_SIZE) {
                              DEBUG && console.error("Buffer exceeded max size"); buffer = "";
                              messages.value.push({ role: 'error', content: 'Response exceeded size limit' }); break;
                          }
                          buffer += decoder.decode(value, { stream: true });
                          buffer = processBuffer(buffer, assistantMessage); // Use local processBuffer

                      } catch (error) {
                           DEBUG && console.error('Stream reading error:', error);
                          messages.value.push({ role: 'error', content: 'Connection error while receiving data' }); break;
                      }
                  }
                  if (!hasFinalContentStarted.value && activeToolCallInfo.value) {
                      setIndicator(null, null); // Final indicator clear
                  }
              } else { // Non-streaming
                  const data: AgentResponse = await response.json();
                  const toolResponses = data.tool_results?.map(tr => ({ ...tr, status: tr.error ? 'error' : 'completed' } as DisplayToolResponse)) || [];
                  // *** Pass subAgentTimelines to computeGroupedTools ***
                  const grouped = computeGroupedTools(
                      toolResponses,
                      subAgentTimelines // Pass reactive state directly
                  );
                  messages.value.push({
                      role: 'assistant',
                      content: data.content,
                      toolResponses: toolResponses,
                      groupedToolResponses: grouped
                  });
                  setIndicator(null, null);
              }
              isRetrying.value = false; // Mutate ref passed in

          } catch (error: unknown) {
               DEBUG && console.error('Error during fetch:', error);
              if (retryCount.value < MAX_RETRIES) { // Use local retryCount
                  const existingRetryMsgIndex = messages.value.findIndex(m => m.role === 'error' && m.isRetryMessage);
                  const retryMsg = `Connection issue. Retrying in ${RETRY_DELAYS[retryCount.value] / 1000}s... (${retryCount.value + 1}/${MAX_RETRIES})`;
                  if (existingRetryMsgIndex === -1) messages.value.push({ role: 'error', content: retryMsg, isRetryMessage: true });
                  else messages.value[existingRetryMsgIndex].content = retryMsg;

                  retryCount.value++; // Increment local retry count
                  await new Promise(resolve => setTimeout(resolve, RETRY_DELAYS[retryCount.value - 1]));
                  return fetchWithRetry(); // Recurse
              } else { // Max retries reached
                  messages.value = messages.value.filter(m => !m.isRetryMessage);
                  let errorMessage = 'Connection failed after multiple attempts.';
                  if (error instanceof Error) errorMessage = error.message || errorMessage;
                  else if (typeof error === 'string') errorMessage = error;
                  messages.value.push({ role: 'error', content: errorMessage });
                  isRetrying.value = false; // Mutate ref passed in
              }
          } finally {
              if (!isRetrying.value) { // Check ref passed in
                  isLoading.value = false; // Mutate ref passed in
              }
          }
      };
      // --- End fetchWithRetry internal function ---

      await fetchWithRetry(); // Initial call

      if (isLoading.value) {
          isLoading.value = false; // Ensure loading is off at end of stream
      }
  };

  // --- Tool Retry API Call ---
  const retryToolCall = async (toolResponse: DisplayToolResponse) => {
      if (!toolResponse || toolResponse.status !== 'error') return;

      // Update state directly on the toolResponse object (it's reactive)
      toolResponse.status = 'processing';
      toolResponse.result = 'Retrying...';
      toolResponse.retryCount = (toolResponse.retryCount || 0) + 1;

      try {
          const response = await fetch('/api/retry-tool', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                  tool_call_id: toolResponse.tool_call_id,
                  execution_id: toolResponse.execution_id,
                  name: toolResponse.name,
                  arguments: toolResponse.arguments
              })
          });
          if (!response.ok) {
              let detail = 'Retry request failed'; try { const d = await response.json(); detail = d.detail || `Status: ${response.status}`; } catch { detail = `Status: ${response.status}`; } throw new Error(detail);
          }
          const result = await response.json();
          toolResponse.result = result.result; // Assuming { result: ... }
          toolResponse.status = 'completed';
      } catch (error: unknown) {
           DEBUG && console.error('[API] Tool retry failed:', error);
          let errMsg = 'Unknown error'; if (error instanceof Error) errMsg = error.message; else if (typeof error === 'string') errMsg = error;
          toolResponse.result = `Retry attempt ${toolResponse.retryCount} failed: ${errMsg}`;
          toolResponse.status = 'error';
      }
  };

  // --- Utility Functions ---
  const copyToClipboard = async (text: string) => {
      try {
          await navigator.clipboard.writeText(text);
           DEBUG && console.log('Copied to clipboard');
      } catch (err) {
          console.error('Failed to copy text: ', err);
          // Maybe show feedback to user?
      }
  };

  const prettyPrint = (data: any): string => {
      if (data === undefined || data === null) return '';

      // *** Add Error Message Extraction Logic ***
      // Check if it's the specific array structure from the screenshot
      if (Array.isArray(data) && data.length > 0 && typeof data[0] === 'object' && data[0] !== null && 'message' in data[0]) {
          // Extract and return just the message content
          return data[0].message || '[Error message not found]';
      }
      // *** End Error Message Extraction Logic ***

      // Existing logic for general objects/strings
      if (typeof data === 'string') {
          try {
              // Attempt to parse/re-stringify for consistent formatting of JSON strings
              return JSON.stringify(JSON.parse(data), null, 2);
          } catch {
              return data; // Return raw string if not JSON
          }
      }
      try {
          // General JSON stringification for other objects
          return JSON.stringify(data, null, 2);
      } catch (e) {
           DEBUG && console.error('[Util] Error pretty printing:', e); return '[Error displaying]';
      }
  };

  // --- Return exposed state and functions ---
  return {
    // Indicator state (read-only needed by display)
    activeToolCallInfo,
    hasFinalContentStarted,
    // --- EXPOSE plannerState if needed by the component using this composable ---
    plannerState,
    // Functions
    sendMessage, // Main function to trigger API call
    retryToolCall,
    copyToClipboard,
    prettyPrint, // Expose if needed by display components
    // No need to expose setIndicator, processBuffer, handleStreamChunk if only used internally
    // Expose indicator cleanup if needed on unmount?
    clearPendingIndicator: () => {
        if (pendingIndicatorTimeoutId.value) {
            clearTimeout(pendingIndicatorTimeoutId.value);
            pendingIndicatorTimeoutId.value = null;
        }
    }
  };
}