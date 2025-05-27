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
  ErrorChunk,
  ReasoningStartChunk,
  ReasoningChunkChunk,
  ReasoningEndChunk,
  ReflectionStartChunk,
  ReflectionStepChunk,
  ReflectionEndChunk,
  ContentRefinementStartChunk,
  ContentRefinementEndChunk,
  FinalAgentResponseTextChunk
} from '@/types/api';
import type { TimelineEvent } from './useToolStateandLogic';
// Import other composables or stores if needed directly (e.g., toolStore)
import { useToolStore } from '@/stores/tools';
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
    events: Array<TimelineEvent>;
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
    events: Array<TimelineEvent>;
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
              // *** UPDATE to use timelineData.events ***
              group.nestedToolCallCount = timelineData?.events?.filter(event => event.type === 'tool').length || 0;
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

  // --- ADD IT HERE ---
  const activePrimaryToolCalls = reactive(new Set<string>()); // Stores tool_call_ids of active primary agent tools

  // --- SIMPLIFIED plannerState ---
  const plannerState = reactive({
    isPlanning: false,
    accumulatedPlanText: "", // To store the textual plan
    error: null as string | { message: string; type?: string; details?: any } | null,
  });
  // You might want to return plannerState from this composable if the parent component needs to observe it for rendering.
  // For example: add `plannerState` to the return object at the end of this function.

  // Modify plannerState or introduce reasoningState
  const reasoningState = reactive({ // Or merge into plannerState
      isActive: false,
      accumulatedText: "",
      error: null as string | null,
      summary: null as string | null,
      call_id: null as string | null,
  });
  
  // Helper to initialize reflection details on a message
  const ensureReflectionDetails = (message: Message) => {
    if (!message.reflectionDetails) {
      message.reflectionDetails = reactive({
        isReflecting: false,
        attempts: 0,
        steps: [],
        finalStatus: undefined,
      });
    }
    return message.reflectionDetails;
  };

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
      const originalContext = data.execution_context;
      const parentContext = (data as any).parent_execution_context; 
      
      // Check if this chunk is from a sub-agent
      // For reasoning/reflection chunks, we need to check if there's an active sub-agent call
      let isSubAgentChunk = false;
      
      if (originalContext?.agent_name && originalContext.agent_name !== PRIMARY_AGENT_NAME) {
          // This chunk is from a sub-agent
          isSubAgentChunk = true;
      } else if (['reasoning_start', 'reasoning_chunk', 'reasoning_end', 'reflection_start', 
                  'reflection_step', 'content_refinement_start', 'content_refinement_end', 
                  'reflection_end'].includes(data.type)) {
          // Check if we have an active sub-agent call that would own these chunks
          // Look through active tool calls to see if any are sub-agents
          if (targetMessage.toolResponses) {
              const activeSubAgent = targetMessage.toolResponses.find(tr => 
                  tr.status === 'processing' && 
                  tr.execution_context?.callable_type === 'sub_agent'
              );
              if (activeSubAgent) {
                  // These reasoning/reflection chunks belong to the sub-agent
                  isSubAgentChunk = true;
                  // Set the parent context manually so updateSubAgentContent can process it
                  (data as any).parent_execution_context = {
                      tool_call_id: activeSubAgent.tool_call_id,
                      tool_name: activeSubAgent.name,
                      agent_name: PRIMARY_AGENT_NAME
                  };
              }
          }
      }
      
      const isForwardedSubAgentChunk = isSubAgentChunk || (originalContext?.agent_name &&
                                   originalContext.agent_name !== PRIMARY_AGENT_NAME &&
                                   parentContext);

      if (isForwardedSubAgentChunk) {
          // Delegate to updateSubAgentContent, which now also needs to handle these new chunk types
          // for sub-agent reasoning/reflection and store them in subAgentTimelines.
          // updateSubAgentContent will need significant updates.
          updateSubAgentContent(targetMessage, data); // This function needs to be expanded

          // Indicator logic for sub-agent's internal reasoning/reflection
          if (data.type === 'reasoning_start') {
              setIndicator(`Reasoning (${originalContext?.agent_name || 'Sub-Agent'})...`, 'thinking');
          } else if (data.type === 'reflection_start') {
              setIndicator(`Reflecting (${originalContext?.agent_name || 'Sub-Agent'})...`, 'thinking');
          } else if (data.type === 'reasoning_end' || data.type === 'reflection_end') {
              // If sub-agent finishes reasoning/reflection, what should indicator show?
              // Probably back to the sub-agent running or its next tool.
              // This requires a bit more state or context. For now, maybe:
              if (parentContext?.agent_name || originalContext?.agent_name) {
                  setIndicator(`Running ${originalContext?.agent_name || 'Sub-Agent'}...`, 'sub_agent_icon');
              }
          }
          // Tool start/end for sub-agent's tools are already handled.

      } else { // Primary Agent or Stream Control Chunks
          switch (data.type) {
              case 'content':
              const contentChunk = data as ContentChunk;
                  if ((!originalContext || originalContext.agent_name === PRIMARY_AGENT_NAME) && !reasoningState.isActive && !plannerState.isPlanning) {
                  if (!hasFinalContentStarted.value) {
                          if (activePrimaryToolCalls.size === 0 && !plannerState.isPlanning) { // Only clear if no tools/planning active
                            setIndicator(null, null); 
                          }
                      hasFinalContentStarted.value = true;
                      }
                    targetMessage.content += contentChunk.content || "";
                  }
                  break;

              case 'tool_start':
                  // ... (existing logic for primary tool_start, including activePrimaryToolCalls.add and setIndicator)
                  const tsChunk = data as ToolStartChunk;
                  addToolCallPlaceholder(targetMessage, tsChunk);
                   if (tsChunk.tool_call_id) activePrimaryToolCalls.add(tsChunk.tool_call_id);
                   if (tsChunk.name) setIndicator(`Running ${tsChunk.name}...`, tsChunk.icon ?? null);
                  break;

              case 'tool_end':
                  // ... (existing logic for primary tool_end, including activePrimaryToolCalls.delete and indicator update)
                  const teChunk = data as ToolEndChunk;
                  updateToolResponse(targetMessage, teChunk);
                  if (teChunk.tool_call_id) activePrimaryToolCalls.delete(teChunk.tool_call_id);
                  // ... (rest of existing indicator logic for tool_end)
                  if (activePrimaryToolCalls.size > 0) {
                      let indicatorText = 'Thinking...';
                      let indicatorIcon = 'thinking';
                      const lastActiveCallId = Array.from(activePrimaryToolCalls).pop();
                      if (lastActiveCallId) {
                          const stillActiveTool = targetMessage.toolResponses?.find(tr => tr.tool_call_id === lastActiveCallId);
                          if (stillActiveTool?.name) {
                              indicatorText = `Running ${stillActiveTool.name}...`;
                              indicatorIcon = stillActiveTool.icon || 'thinking';
                          }
                      }
                      setIndicator(indicatorText, indicatorIcon);
                  } else if (!hasFinalContentStarted.value && !plannerState.isPlanning && !reasoningState.isActive) {
                  setIndicator('Thinking...', 'thinking');
              }
                  break;
            
              // --- REASONING CHUNKS for Primary Agent ---
              case 'reasoning_start':
                  DEBUG && console.log("[API Stream] Primary agent reasoning_start");
                  // Use plannerState or a dedicated reasoningState for MasterAgent
                  if (!targetMessage.planDetails) { // Or a new reasoningDetails field
                      targetMessage.planDetails = { text: '', isExpanded: false, status: 'pending', error: null };
                  }
                  targetMessage.planDetails.status = 'pending'; // Mark as "reasoning in progress"
                  targetMessage.planDetails.text = ""; // Clear previous
                  targetMessage.planDetails.error = null;
                  setIndicator('Reasoning...', 'thinking'); // Or 'Planning...' if using same state
                  reasoningState.isActive = true;
                  reasoningState.accumulatedText = "";
                  reasoningState.error = null;
                  reasoningState.call_id = (data as ReasoningStartChunk).call_id || null;
                  break;

              case 'reasoning_chunk':
                  DEBUG && console.log("[API Stream] Primary agent reasoning_chunk");
                  if (reasoningState.isActive) {
                      reasoningState.accumulatedText += (data as ReasoningChunkChunk).content || "";
                      if (targetMessage.planDetails) { // Update live
                          targetMessage.planDetails.text = reasoningState.accumulatedText;
                      }
                  }
                  break;

              case 'reasoning_end':
                  DEBUG && console.log("[API Stream] Primary agent reasoning_end");
                  if (targetMessage.planDetails) {
                      targetMessage.planDetails.text = reasoningState.accumulatedText; // Ensure final text
                      targetMessage.planDetails.status = reasoningState.error ? 'error' : 'completed';
                      if (reasoningState.error) targetMessage.planDetails.error = { message: reasoningState.error };
                  }
                  reasoningState.isActive = false;
                  reasoningState.summary = (data as ReasoningEndChunk).reasoning_summary || null;
                  // Decide what indicator to show now. If no tools and no content, "Thinking..."
                  if (activePrimaryToolCalls.size === 0 && !hasFinalContentStarted.value && !plannerState.isPlanning) {
                     setIndicator('Thinking...', 'thinking');
                  }
                  break;

              // --- REFLECTION CHUNKS for Primary Agent ---
              case 'reflection_start':
                  DEBUG && console.log("[API Stream] Primary agent reflection_start");
                  const rDetailsStart = ensureReflectionDetails(targetMessage);
                  rDetailsStart.isReflecting = true;
                  rDetailsStart.attempts = (data as ReflectionStartChunk).attempt || rDetailsStart.attempts + 1;
                  rDetailsStart.maxAttempts = (data as ReflectionStartChunk).max_attempts;
                  // Add a step to visually indicate reflection started
                  rDetailsStart.steps.push({ type: 'assessment', summary: `Reflection Attempt ${rDetailsStart.attempts}`});
                  setIndicator('Reflecting...', 'thinking');
                  break;

              case 'reflection_step':
                  DEBUG && console.log("[API Stream] Primary agent reflection_step");
                  const rDetailsStep = ensureReflectionDetails(targetMessage);
                  const stepData = data as ReflectionStepChunk;
                  rDetailsStep.steps.push({
                      type: 'assessment',
                      summary: stepData.summary || "Processing assessment...",
                      is_adequate: stepData.is_adequate,
                  });
                  // Indicator might show "Refining..." if !is_adequate soon
                  break;
              
              case 'content_refinement_start':
                  DEBUG && console.log("[API Stream] Primary agent content_refinement_start");
                  const rDetailsRefineStart = ensureReflectionDetails(targetMessage);
                  rDetailsRefineStart.steps.push({ type: 'refinement_start', summary: "Refining answer..." });
                  // No change to main targetMessage.content yet, refinement chunks will update it
                  setIndicator('Refining...', 'thinking');
                  break;
              
              // 'content' chunks with 'is_refinement: true' would be handled by the existing 'content' case
              // but we need to ensure they update targetMessage.content *and* potentially a "current refinement step content"

              case 'content_refinement_end':
                  DEBUG && console.log("[API Stream] Primary agent content_refinement_end");
                  const rDetailsRefineEnd = ensureReflectionDetails(targetMessage);
                  const lastRefStep = rDetailsRefineEnd.steps[rDetailsRefineEnd.steps.length -1];
                  if(lastRefStep && lastRefStep.type === 'refinement_start') lastRefStep.type = 'refinement_end'; // Mark as complete
                  // After refinement, indicator usually goes back to 'Reflecting...' for next assessment or 'Thinking...'
                  setIndicator('Reflecting...', 'thinking'); 
                  break;

              case 'reflection_end':
                  DEBUG && console.log("[API Stream] Primary agent reflection_end");
                  const rDetailsEnd = ensureReflectionDetails(targetMessage);
                  rDetailsEnd.isReflecting = false;
                  rDetailsEnd.finalStatus = (data as ReflectionEndChunk).status;
                   rDetailsEnd.steps.push({ type: 'reflection_end', status: (data as ReflectionEndChunk).status});
                  // Indicator logic similar to reasoning_end
                  if (activePrimaryToolCalls.size === 0 && !hasFinalContentStarted.value && !plannerState.isPlanning) {
                setIndicator('Thinking...', 'thinking'); 
                  }
                  break;

              case 'final_agent_response_text':
                  DEBUG && console.log('[API Stream] Received final_agent_response_text for primary agent');
                  const fatChunk = data as FinalAgentResponseTextChunk;
                  targetMessage.content = fatChunk.content || ""; // Set the definitive final content
                  if (activePrimaryToolCalls.size === 0 && !plannerState.isPlanning && !reasoningState.isActive) {
                setIndicator(null, null);
              }
                  hasFinalContentStarted.value = true; 
                  break;
              
              // --- ADD 'stream_start' CASE HERE ---
              case 'stream_start':
                  DEBUG && console.log('[API Stream] Stream started (received stream_start chunk for primary path).');
              hasFinalContentStarted.value = false;
                  // Reset planner/reasoning states if they are active for the primary agent
              plannerState.isPlanning = false;
              plannerState.accumulatedPlanText = "";
              plannerState.error = null;
                  reasoningState.isActive = false;
                  reasoningState.accumulatedText = "";
                  reasoningState.error = null;
                  // activePrimaryToolCalls should be cleared when a new message sends, 
                  // but good to ensure it's clear at a definitive stream start too.
                  // activePrimaryToolCalls.clear(); // Or handle this in sendMessage
                  // Set initial indicator if desired, e.g., 'Thinking...'
                  // setIndicator('Thinking...', 'thinking'); // This might already be handled by sendMessage
                  break;

              // ... existing cases for planner_*, stream_end, turn_boundary ...
              case 'stream_end':
              DEBUG && console.log('[API Stream] Stream ended.');
                  if (activePrimaryToolCalls.size === 0 && !hasFinalContentStarted.value && !plannerState.isPlanning && !reasoningState.isActive) {
                      DEBUG && console.log('[API Stream] Stream ended cleanly. Clearing indicator.');
                  setIndicator(null, null);
              }
              plannerState.isPlanning = false;
                  reasoningState.isActive = false;
                  activePrimaryToolCalls.clear();
                  break;

              default:
                  DEBUG && console.warn("Received unknown chunk type for primary agent path:", data);
                  break;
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
      // REMOVED DEBUG LOGGING from here

      const userMessageContent = newMessage.value;
      if (!userMessageContent.trim()) return;

      hasFinalContentStarted.value = false;
      setIndicator('Thinking...', 'thinking');
      if (pendingIndicatorTimeoutId.value) clearTimeout(pendingIndicatorTimeoutId.value);
      pendingIndicatorTimeoutId.value = null;
      clearToolState(); 

      const historyForBackend = messages.value.map(msg => ({ 
          role: msg.role, 
          content: msg.content,
          tool_calls: msg.tool_calls || undefined 
      }));
      

      const newUserMessageForUi: Message = { 
        id: generateMsgId(), 
        role: 'user', 
        content: userMessageContent 
      };
      
      messages.value.push(newUserMessageForUi);
    
      
      newMessage.value = ''; 
      isLoading.value = true;
      retryCount.value = 0;

      const fetchWithRetry = async () => {
          const assistantMessageReactive: Message = reactive({ 
            id: generateMsgId(), 
            role: 'assistant', 
            content: '', 
            toolResponses: [], 
            groupedToolResponses: [], 
            planDetails: undefined 
          });
          messages.value.push(assistantMessageReactive); // Add placeholder to UI

          try {
              isRetrying.value = retryCount.value > 0;

              const payloadForBackend = {
                  message: userMessageContent,
                  history: historyForBackend, 
                  stream: toolStore.streamingEnabled, 
                  enabled_tools: toolStore.getSelectedTools() 
              };
              // console.log('[fetchWithRetry] Payload OBJECT about to be stringified:', JSON.parse(JSON.stringify(payloadForBackend)));


              const response = await fetch('/api/agent', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify(payloadForBackend),
                  signal: AbortSignal.timeout(120000)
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
                                  // DEBUG && if(buffer.trim()) console.warn("[API Stream] Final unprocessed buffer:", buffer.substring(0,30));
                              }
                              assistantMessageReactive.groupedToolResponses = computeGroupedTools(
                                  assistantMessageReactive.toolResponses,
                                  subAgentTimelines // Pass reactive state directly
                              );
                              break; // Exit stream reading loop
                          }
                          if (buffer.length > MAX_BUFFER_SIZE) { // Buffer overflow protection
                              DEBUG && console.error("[API Stream] Buffer size limit exceeded."); 
                              buffer = ""; // Clear buffer to prevent further issues
                              assistantMessageReactive.content = '[Error: Response stream too large]';
                              assistantMessageReactive.role = 'error';
                              break; // Exit stream reading loop
                          }
                          buffer += decoder.decode(value, { stream: true });
                          buffer = processBuffer(buffer, assistantMessageReactive);
                      } catch (streamReadError) { // Catch errors during reader.read() or processing
                           DEBUG && console.error('[API Stream] Error reading or processing stream chunk:', streamReadError);
                           assistantMessageReactive.content = '[Error: Connection issue while streaming data]';
                           assistantMessageReactive.role = 'error';
                           break; // Exit stream reading loop
                      }
                  }
                  if (!hasFinalContentStarted.value && activeToolCallInfo.value) { // If a tool was active but no content came after
                      setIndicator(null, null); 
                  }
              } else { // Non-streaming response
                  const data: AgentResponse = await response.json();
                  const toolResponses = data.tool_results?.map(tr => ({ ...tr, id: tr.call_id || generateMsgId(), status: tr.error ? 'error' : 'completed' } as DisplayToolResponse)) || [];
                  const grouped = computeGroupedTools(toolResponses, subAgentTimelines);
                  
                  Object.assign(assistantMessageReactive, { // Update reactive message
                      content: data.content,
                      toolResponses: toolResponses,
                      groupedToolResponses: grouped,
                      // planDetails: data.planDetails // If non-streaming includes plan details
                  });
                  setIndicator(null, null); // Clear indicator after non-streaming response
              }
              isRetrying.value = false; // Reset retry state on success
          } catch (error: unknown) { // Catch errors from fetch or initial response handling
               const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageReactive.id && m.content === '' && (!m.toolResponses || m.toolResponses.length === 0));
               if (placeholderIndex > -1) messages.value.splice(placeholderIndex, 1); // Remove placeholder if it's still empty

               DEBUG && console.error('[API Stream] Fetch/Retry error:', error);
              if (retryCount.value < MAX_RETRIES) {
                  const existingRetryMsgIndex = messages.value.findIndex(m => m.role === 'error' && m.isRetryMessage);
                  const retryMsgContent = `Connection issue. Retrying in ${RETRY_DELAYS[retryCount.value] / 1000}s... (${retryCount.value + 1}/${MAX_RETRIES})`;
                  
                  if (existingRetryMsgIndex === -1) {
                      messages.value.push({ 
                        id: generateMsgId(),
                        role: 'error', 
                        content: retryMsgContent, 
                        isRetryMessage: true 
                      });
                  } else {
                      messages.value[existingRetryMsgIndex].content = retryMsgContent;
                  }

                  retryCount.value++;
                  await new Promise(resolve => setTimeout(resolve, RETRY_DELAYS[retryCount.value - 1]));
                  return fetchWithRetry(); // Recursive call for retry
              } else { // Max retries exceeded
                  messages.value = messages.value.filter(m => !m.isRetryMessage);
                  let errorMessageContent = 'Connection failed after multiple attempts.';
                  if (error instanceof Error) errorMessageContent = error.message || errorMessageContent;
                  else if (typeof error === 'string') errorMessageContent = error;
                  
                  messages.value.push({ id: generateMsgId(), role: 'error', content: errorMessageContent });
                  isRetrying.value = false;
              }
          } finally {
              if (!isRetrying.value) { // Ensure loading is false if not retrying
                  isLoading.value = false;
              }
          }
      };
      
      await fetchWithRetry();

      // Fallback to ensure isLoading is false if missed in finally (e.g., unhandled exception before finally)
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

  // Optional: Clear timeout on component unmount
  // onUnmounted(() => {
  //   if (pendingIndicatorTimeoutId.value) {
  //     clearTimeout(pendingIndicatorTimeoutId.value);
  //   }
  //   activePrimaryToolCalls.clear(); // Also clear this if needed
  // });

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
        // activePrimaryToolCalls.clear(); // Decide if clearing this here makes sense or only on new message / stream end
    }
  };
}
