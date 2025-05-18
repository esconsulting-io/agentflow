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
  // *** UPDATE subAgentTimelines type from useToolStateAndLogic ***
  subAgentTimelines: UnwrapNestedRefs<Record<string, {
    thought_messages: Array<{id: string, type: 'thought', content: string, status: 'streaming' | 'completed'}>;
    tool_calls: Array<{id: string, type: 'tool', data: any}>;
    status: 'in_progress' | 'completed' | 'error';
  }>>;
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
  timelines: Record<string, {
    thought_messages: Array<{id: string, type: 'thought', content: string, status: 'streaming' | 'completed'}>;
    tool_calls: Array<{id: string, type: 'tool', data: any}>;
    status: 'in_progress' | 'completed' | 'error';
  }>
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
              const timelineData = timelines[group.subAgentCall.tool_call_id];
              // *** UPDATE to use timelineData.tool_calls ***
              // Ensure each event in tool_calls has a 'type' property if filter relies on it
              // Based on useToolStateAndLogic, tool_calls items are { id: string, type: 'tool', data: any }
              // So event.type should be 'tool' for these items.
              group.nestedToolCallCount = timelineData?.tool_calls?.filter(event => event.type === 'tool').length || 0;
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
      const originalContext = data.execution_context; // Context from the originating agent (e.g., SalesforceAgent)
      // parent_execution_context is added by the MasterAgent's ConversationManager when forwarding sub-agent chunks
      const parentContext = (data as any).parent_execution_context; 

      // Determine if this chunk is for a sub-agent's activity being forwarded
      const isForwardedSubAgentChunk = originalContext?.agent_name &&
                                   originalContext.agent_name !== PRIMARY_AGENT_NAME &&
                                   parentContext;
                                   // parentContext.agent_name === PRIMARY_AGENT_NAME // Also useful check

      if (isForwardedSubAgentChunk) {
          // Retrieve sub-agent name from context
          const subAgentName = originalContext?.agent_name || 'unknown';
          DEBUG && console.log(`[API Stream] Handling chunk from sub-agent: ${subAgentName}, type: ${data.type}`); // Made less verbose
          
          // If this is content between tool calls, we need to display it
          if (data.type === 'content') {
              // Update the sub-agent timeline with this intermediate thinking
              updateSubAgentContent(targetMessage, data);
          } else if (data.type === 'tool_start') {
              // Process tool calls within the sub-agent
              updateSubAgentContent(targetMessage, data);
              
              // Show the specific tool being run by the subAgent in the indicator
              const toolStartChunk = data as ToolStartChunk;
              if (toolStartChunk.name) {
                  setIndicator(`Running ${toolStartChunk.name}...`, toolStartChunk.icon ?? null);
              }
          } else if (data.type === 'tool_end') {
              // Process tool call results within the sub-agent
              updateSubAgentContent(targetMessage, data);
              
              // Reset indicator back to show the parent subAgent after tool completes
              const toolEndChunk = data as ToolEndChunk;
              if (parentContext?.agent_name) {
                  setIndicator(`Running ${parentContext.agent_name}...`, 'sub_agent_icon');
              }
          }
      } else {
          // This chunk is for the Primary Agent, a planner chunk, or a direct stream control chunk.
          if (data.type === 'content') {
              const contentChunk = data as ContentChunk;
              // Ensure it's primary agent content and not during planning
              if ((!originalContext || originalContext.agent_name === PRIMARY_AGENT_NAME) && !plannerState.isPlanning) {
                  if (!hasFinalContentStarted.value) {
                      setIndicator(null, null); // Clear indicator when primary content starts
                      hasFinalContentStarted.value = true;
                      DEBUG && console.log('[API Stream] First primary content received, clearing indicator.');
                  }
                  // Look for duplicates before adding content
                  const timelineEntry = subAgentTimelines[data.execution_context?.agent_name || ''];
                  const isDuplicate = timelineEntry?.thought_messages?.some(item => 
                    item.type === 'thought' && item.content === contentChunk.content
                  );

                  if (!isDuplicate) {
                    targetMessage.content += contentChunk.content || "";
                  }
              } else if (originalContext?.agent_name !== PRIMARY_AGENT_NAME && !parentContext) {
                  // This case should ideally not happen if sub-agent chunks are always forwarded with parent_context.
                  // However, if it does, it means updateSubAgentContent might need to be called here too.
                  // For now, let's log it.
                  DEBUG && console.warn('[Stream] Content chunk from non-primary agent without parent_context:', data);
                  // Fallback: treat as primary content or call updateSubAgentContent based on more conditions.
                  // updateSubAgentContent(targetMessage, data); // Tentative: might be too broad
              }
          } else if (data.type === 'tool_start') {
              const toolStartChunk = data as ToolStartChunk;
              DEBUG && console.log(`[API Stream] Primary agent tool_start: ${toolStartChunk.name}`); // Made less verbose
              addToolCallPlaceholder(targetMessage, toolStartChunk); // For primary agent's tools
              if (toolStartChunk.name) {
                  setIndicator(`Running ${toolStartChunk.name}...`, toolStartChunk.icon ?? null);
              }
          } else if (data.type === 'tool_end') {
              const toolEndChunk = data as ToolEndChunk;
              DEBUG && console.log(`[API Stream] Primary agent tool_end: ${toolEndChunk.name}`); // Made less verbose
              updateToolResponse(targetMessage, toolEndChunk); // For primary agent's tools
              
              // If this tool_end is for the sub-agent tool call itself (e.g. "SalesforceAgent" finishing)
              if (activeToolCallInfo.value && toolEndChunk.name === activeToolCallInfo.value.name) {
                  setIndicator('Thinking...', 'thinking');
              } else if (!activeToolCallInfo.value && !hasFinalContentStarted.value && !plannerState.isPlanning) {
                  // If no specific tool was active, but we haven't started final content or planning, still show thinking.
                  setIndicator('Thinking...', 'thinking');
              }
          } else if (data.type === 'error' || data.type === 'error_chunk') {
              const errorChunk = data as ErrorChunk;
              DEBUG && console.error('[API Stream] Primary agent received error chunk:', errorChunk.error.message); // Made less verbose
              updateToolResponse(targetMessage, errorChunk);
              setIndicator('Error occurred', 'thinking');
          } else if (data.type === 'planner_start') {
            const plannerStartChunk = data as PlannerStartChunk;
            DEBUG && console.log("[API Stream] Planner phase started."); // Made less verbose
            setIndicator('Planning...', 'thinking');
            plannerState.isPlanning = true;
            plannerState.accumulatedPlanText = "";
            plannerState.error = null;
          } else if (data.type === 'planner_content_chunk') {
            const plannerContentChunk = data as PlannerContentChunk;
            DEBUG && console.log("[API Stream] Planner content chunk received."); // Made less verbose
            plannerState.accumulatedPlanText += plannerContentChunk.content;
          } else if (data.type === 'planner_error') {
            const plannerErrorChunk = data as PlannerErrorChunk;
            DEBUG && console.error("[API Stream] Planner phase error:", plannerErrorChunk.error); // Made less verbose
            plannerState.error = typeof plannerErrorChunk.error === 'string' ? { message: plannerErrorChunk.error } : plannerErrorChunk.error;
            if (plannerErrorChunk.details && typeof plannerState.error === 'object' && plannerState.error !== null) {
                (plannerState.error as any).details = plannerErrorChunk.details;
            }
            setIndicator('Planning Error', 'thinking');
          } else if (data.type === 'planner_end') {
            const plannerEndChunk = data as PlannerEndChunk;
            DEBUG && console.log("[API Stream] Planner phase ended. Plan needed:", plannerEndChunk.plan_needed); // Made less verbose

            plannerState.isPlanning = false; 

            const planWasNeededAccordingToChunk = plannerEndChunk.plan_needed === true;
            const hasErrorToDisplay = !!plannerState.error;
            let planTextToDisplay = plannerState.accumulatedPlanText; // From planner_content_chunks

            if (!planTextToDisplay && plannerEndChunk.full_plan_text) {
                planTextToDisplay = plannerEndChunk.full_plan_text;
                DEBUG && console.log("[API Stream] Using full_plan_text from planner_end chunk.");
            }
            
            if (!planTextToDisplay && plannerEndChunk.plan_steps && Array.isArray(plannerEndChunk.plan_steps) && plannerEndChunk.plan_steps.length > 0) {
                DEBUG && console.log("[API Stream] Formatting plan_steps from planner_end chunk for display (steps only).");
                planTextToDisplay = plannerEndChunk.plan_steps.map(step => `- ${step}`).join('\n'); 
            } else if (!planTextToDisplay && planWasNeededAccordingToChunk && plannerEndChunk.reasoning && !(plannerEndChunk.plan_steps && plannerEndChunk.plan_steps.length > 0) ) {
                planTextToDisplay = `Agent Reasoning: ${plannerEndChunk.reasoning}\n\n(No specific plan steps were detailed further by the planner).`;
            } else if (!planTextToDisplay && plannerEndChunk.plan_needed === false) {
                DEBUG && console.log("Planner indicated no plan was needed.");
                planTextToDisplay = "No specific plan steps were deemed necessary for this request.";
            } else if (!planTextToDisplay && planWasNeededAccordingToChunk) {
                 planTextToDisplay = "A plan was intended, but no steps were provided in the final planner output.";
            }

            if (hasErrorToDisplay || (planWasNeededAccordingToChunk && planTextToDisplay && planTextToDisplay.trim() !== "")) {
                if (!targetMessage.planDetails) { 
                     targetMessage.planDetails = {
                        text: '', isExpanded: false, status: 'pending', error: null,
                    };
                }
                targetMessage.planDetails.text = planTextToDisplay || ""; 
                targetMessage.planDetails.status = hasErrorToDisplay ? 'error' : 'completed';
                targetMessage.planDetails.error = plannerState.error;
                DEBUG && console.log("[API Stream] Updated targetMessage.planDetails. Status:", targetMessage.planDetails.status); // Made less verbose
            } else {
                if (targetMessage.planDetails && targetMessage.planDetails.status === 'pending') {
                    targetMessage.planDetails = undefined; 
                }
                DEBUG && console.log("[API Stream] Planner indicated no plan was needed or generated no displayable output. No planDetails set/kept for message ID:", targetMessage.id);
            }
            
            if (!hasErrorToDisplay) {
              if (targetMessage.planDetails || !hasFinalContentStarted.value) {
                setIndicator('Thinking...', 'thinking'); 
              } else {
                setIndicator(null, null);
              }
            } else {
              if (hasFinalContentStarted.value) {
                setIndicator(null, null);
              }
            }
          } else if (data.type === 'stream_start') {
              DEBUG && console.log('[API Stream] Stream started.');
              hasFinalContentStarted.value = false;
              plannerState.isPlanning = false;
              plannerState.accumulatedPlanText = "";
              plannerState.error = null;
          } else if (data.type === 'stream_end') {
              DEBUG && console.log('[API Stream] Stream ended.');
              if (!hasFinalContentStarted.value && !plannerState.isPlanning && !activeToolCallInfo.value) {
                  DEBUG && console.log('[API Stream] Stream ended without primary output, planning, or tool activity for primary agent. Clearing indicator.');
                  setIndicator(null, null);
              }
              plannerState.isPlanning = false;
          } else if (data.type === 'turn_boundary') {
              DEBUG && console.log('[API Stream] Received turn_boundary.');
              // Only add for primary agent content turns, or if it's a general turn boundary
              // not specific to a sub-agent's internal dialogue that is already formatted.
              if (!isForwardedSubAgentChunk) { // Check if it's not a sub-agent chunk that might handle its own formatting
                   targetMessage.content += '\n\n';
              }
          } else {
              DEBUG && console.warn("Received unknown chunk type in handleStreamChunk:", data);
          }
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
                   DEBUG && console.error('[API Stream] Error parsing chunk:', e.message, 'Raw line start:', line.substring(0, 30)); // Made less verbose
              }
          }
      }
      return buffer;
  };

  // Helper to generate unique IDs (if you don't have one already)
  // You can use a more robust UUID library like `uuid` if preferred.
  const generateMsgId = () => `msg_${Date.now()}_${Math.random().toString(36).substring(2, 7)}`;

  // --- Main API Call Logic ---
  const sendMessage = async () => {
      const userMessageContent = newMessage.value;
      if (!userMessageContent.trim()) return;

      // Reset state before sending
      hasFinalContentStarted.value = false;
      setIndicator('Thinking...', 'thinking');
      if (pendingIndicatorTimeoutId.value) clearTimeout(pendingIndicatorTimeoutId.value);
      pendingIndicatorTimeoutId.value = null;
      clearToolState(); // Call clear function passed from useToolStateAndLogic

      // Add user message to list WITH AN ID
      messages.value.push({ 
        id: generateMsgId(), // <<< ADD ID HERE
        role: 'user', 
        content: userMessageContent 
      });

      newMessage.value = '';
      isLoading.value = true;
      retryCount.value = 0;

      const fetchWithRetry = async () => {
          // Create the assistant message placeholder WITH AN ID
          // This is the reactive object that will be updated.
          const assistantMessageReactive: Message = reactive({ 
            id: generateMsgId(), // <<< ADD ID HERE
            role: 'assistant', 
            content: '', 
            toolResponses: [], 
            groupedToolResponses: [], 
            planDetails: undefined 
          });
          // Push it early so the UI can react to it.
          messages.value.push(assistantMessageReactive);

          try {
              isRetrying.value = retryCount.value > 0;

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
                  // If fetch fails hard, remove the placeholder assistant message before error/retry
                  const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageReactive.id);
                  if (placeholderIndex > -1) {
                      messages.value.splice(placeholderIndex, 1);
                  }
                  const errorData = await response.json().catch(() => ({ detail: 'Failed to fetch response' }));
                  throw new Error(errorData.detail || `HTTP error! status: ${response.status}`);
              }

              if (toolStore.streamingEnabled) {
                  const reader = response.body?.getReader();
                  if (!reader) { // Handle error if reader is null
                    const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageReactive.id);
                    if (placeholderIndex > -1) messages.value.splice(placeholderIndex, 1);
                    throw new Error('Response body is null');
                  }
                  const decoder = new TextDecoder();
                  let buffer = '';

                  while (true) {
                      try {
                          const { done, value } = await reader.read();
                          if (done) {
                              if (buffer.trim()) { // Process remaining buffer
                                  const lastBoundary = buffer.lastIndexOf('\n\n');
                                  buffer = processBuffer(buffer.substring(0, lastBoundary >= 0 ? lastBoundary : undefined), assistantMessageReactive);
                                  if(buffer.trim()) DEBUG && console.warn("[API Stream] Stream ended with final unprocessed buffer content starting with:", buffer.substring(0,30)) // Made less verbose
                              }
                              // *** Pass subAgentTimelines to computeGroupedTools ***
                              assistantMessageReactive.groupedToolResponses = computeGroupedTools(
                                  assistantMessageReactive.toolResponses,
                                  subAgentTimelines // Pass reactive state directly
                              );
                              break;
                          }
                          if (buffer.length > MAX_BUFFER_SIZE) {
                              DEBUG && console.error("[API Stream] Buffer exceeded max size"); buffer = "";
                              assistantMessageReactive.content = '[Error: Response exceeded size limit]';
                              assistantMessageReactive.role = 'error'; // Change its role
                              // Optionally add more details to assistantMessageReactive.errorDetails or similar
                              break;
                          }
                          buffer += decoder.decode(value, { stream: true });
                          buffer = processBuffer(buffer, assistantMessageReactive); // Use local processBuffer

                      } catch (error) {
                           DEBUG && console.error('[API Stream] Stream reading error:', error);
                           assistantMessageReactive.content = '[Error: Connection error while receiving data]';
                           assistantMessageReactive.role = 'error'; // Change its role
                           break;
                      }
                  }
                  if (!hasFinalContentStarted.value && activeToolCallInfo.value) {
                      setIndicator(null, null); // Final indicator clear
                  }
              } else { // Non-streaming
                  const data: AgentResponse = await response.json();
                  const toolResponses = data.tool_results?.map(tr => ({ ...tr, id: tr.call_id || generateMsgId(), status: tr.error ? 'error' : 'completed' } as DisplayToolResponse)) || [];
                  // *** Pass subAgentTimelines to computeGroupedTools ***
                  const grouped = computeGroupedTools(
                      toolResponses,
                      subAgentTimelines // Pass reactive state directly
                  );
                  
                  // Update the existing assistantMessageReactive object
                  assistantMessageReactive.content = data.content;
                  assistantMessageReactive.toolResponses = toolResponses;
                  assistantMessageReactive.groupedToolResponses = grouped;
                  // Potentially set assistantMessageReactive.planDetails if backend sends it for non-streaming
                  setIndicator(null, null);
              }
              isRetrying.value = false;

          } catch (error: unknown) {
               // Important: If fetchWithRetry failed before successfully populating assistantMessageReactive,
               // ensure the placeholder is removed if it wasn't already.
               const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageReactive.id && m.content === '' && (!m.toolResponses || m.toolResponses.length === 0));
               if (placeholderIndex > -1) {
                    messages.value.splice(placeholderIndex, 1);
               }

               DEBUG && console.error('[API Stream] Error during fetch:', error);
              if (retryCount.value < MAX_RETRIES) {
                  const existingRetryMsgIndex = messages.value.findIndex(m => m.role === 'error' && m.isRetryMessage);
                  const retryMsgContent = `Connection issue. Retrying in ${RETRY_DELAYS[retryCount.value] / 1000}s... (${retryCount.value + 1}/${MAX_RETRIES})`;
                  
                  if (existingRetryMsgIndex === -1) {
                      messages.value.push({ 
                        id: generateMsgId(), // <<< ADD ID HERE
                        role: 'error', 
                        content: retryMsgContent, 
                        isRetryMessage: true 
                      });
                  } else {
                      messages.value[existingRetryMsgIndex].content = retryMsgContent;
                  }

                  retryCount.value++;
                  await new Promise(resolve => setTimeout(resolve, RETRY_DELAYS[retryCount.value - 1]));
                  return fetchWithRetry(); // Recurse
              } else { // Max retries reached
                  messages.value = messages.value.filter(m => !m.isRetryMessage); // Remove any lingering retry message
                  let errorMessageContent = 'Connection failed after multiple attempts.';
                  if (error instanceof Error) errorMessageContent = error.message || errorMessageContent;
                  else if (typeof error === 'string') errorMessageContent = error;
                  
                  messages.value.push({ 
                    id: generateMsgId(), // <<< ADD ID HERE
                    role: 'error', 
                    content: errorMessageContent 
                  });
                  isRetrying.value = false;
              }
          } finally {
              if (!isRetrying.value) {
                  isLoading.value = false;
              }
          }
      };
      
      await fetchWithRetry();

      if (isLoading.value && !isRetrying.value) {
          isLoading.value = false;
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
           DEBUG && console.error('[API Retry] Tool retry failed:', error);
          let errMsg = 'Unknown error'; if (error instanceof Error) errMsg = error.message; else if (typeof error === 'string') errMsg = error;
          toolResponse.result = `Retry attempt ${toolResponse.retryCount} failed: ${errMsg}`;
          toolResponse.status = 'error';
      }
  };

  // --- Utility Functions ---
  const copyToClipboard = async (text: string) => {
      try {
          await navigator.clipboard.writeText(text);
           DEBUG && console.log('[Util] Copied to clipboard');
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
