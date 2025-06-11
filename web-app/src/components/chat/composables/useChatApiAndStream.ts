import { ref, reactive, type Ref, type UnwrapNestedRefs } from 'vue';
// Import types
import type { Message, DisplayToolResponse, GroupedToolResponse, IndicatorState, DisplayableTimelineEvent, StreamingStageData } from './useChatState';
import type { 
  StreamChunk, 
  AgentResponse,
  ContentChunk,
  ToolStartChunk,
  ToolEndChunk,
  PlanningStartChunk, 
  PlanningDataChunk,
  PlanningResultChunk,
  ThinkingStartChunk,
  ThinkingDataChunk,
  ThinkingResultChunk,
  ReflectionStartChunk,
  ReflectionCritiqueDataChunk,
  ReflectionRefinementDataChunk,
  ReflectionResultChunk,
  StatusChunk
} from '@/types/api';
import type { TimelineEvent } from './useToolStateandLogic';
// Import the new chunk utility functions
import { useChunkUtils } from '@/composables/useChunkUtils';
// Import other composables or stores if needed directly (e.g., toolStore)
import { useToolStore } from '@/stores/tools';
// Import unified display system
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
// *** Import SparklesIcon ***
import { SparklesIcon } from '@heroicons/vue/24/outline'; // Or solid
// *** Import CalculatorIcon, CloudIcon, RectangleGroupIcon, BeakerIcon, CpuChipIcon ***
import { BeakerIcon, CpuChipIcon } from '@heroicons/vue/24/solid'; // Keep relevant icons

// Define required arguments for the composable function
interface UseChatApiAndStreamOptions {
  messages: Ref<Message[]>;
  isLoading: Ref<boolean>;
  isRetrying: Ref<boolean>;
  subAgentTimelines: UnwrapNestedRefs<Record<string, {
    events: Array<TimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>>;
  addToolCallPlaceholder: (message: Message, chunk: StreamChunk) => void;
  updateToolResponse: (message: Message, chunk: StreamChunk) => void;
  updateSubAgentContent: (message: Message, chunk: StreamChunk) => void;
  updateToolProgress: (message: Message, chunk: StreamChunk) => void;
  clearToolState: () => void;
  thinkingState: UnwrapNestedRefs<any>;
  plannerState: UnwrapNestedRefs<any>;
  reflectionState: UnwrapNestedRefs<any>;
  indicatorState: UnwrapNestedRefs<IndicatorState>;
}

// --- Configuration ---
const DEBUG = true; // Temporarily enabled to test routing fix
const PRIMARY_AGENT_NAME = 'MasterAgent';

// Safe helper function to get agent name from chunk
const getAgentName = (chunk: any): string => {
  DEBUG && console.log('[DEBUG] Chunk structure:', JSON.stringify(chunk, null, 2));
  
  // Backend provides agent_name directly on the chunk object
  if (chunk.agent_name) {
    return chunk.agent_name;
  }
  
  // Fallback to execution_context.agent_name if it exists (for backward compatibility)
  if (chunk.execution_context?.agent_name) {
    return chunk.execution_context.agent_name;
  }
  
  // Fallback to agent property if it exists
  if (chunk.agent) {
    return chunk.agent;
  }
  
  return 'Unknown';
};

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
    events: Array<TimelineEvent>;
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
    const isSubAgent = first.execution_context?.execution_level === 'sub_agent';

    if (isSubAgent) {
      const nestedCount = first.tool_call_id && timelines[first.tool_call_id]?.events?.filter(e => e.type === 'tool').length || 0;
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
      } as GroupedToolResponse);
    }
  });

  return groups;
}

// Export for unit tests
export { computeGroupedTools };

// --- Helper to insert or update the tool_call_block DisplayableTimelineEvent ---
type SubAgentTimelineMap = Record<string, { events: Array<TimelineEvent>; status: 'in_progress' | 'completed' | 'error' }>;
function refreshToolCallBlock(targetMessage: Message, timelines: SubAgentTimelineMap) {
  if (!targetMessage.toolResponses || targetMessage.toolResponses.length === 0) return;

  // --- Build batches ---
  const topLevel = targetMessage.toolResponses.filter(tr => !tr.parent_tool_call_id && tr.execution_context?.agent_name === PRIMARY_AGENT_NAME);
  if (topLevel.length === 0) return;

  const byBatch: Record<string, DisplayToolResponse[]> = {};
  for (const tr of topLevel) {
    const key = tr.tool_request_batch_id ?? `single_${tr.tool_call_id}`;
    (byBatch[key] ||= []).push(tr);
  }

  // Remove existing tool_call_block events – we'll rebuild them fresh each call
  if (targetMessage.displayableEvents) {
    targetMessage.displayableEvents = targetMessage.displayableEvents.filter(ev => ev.type !== 'tool_call_block');
  }

  // Re-add one block per batch
  Object.entries(byBatch).forEach(([batchKey, calls]) => {
    const grouped = computeGroupedTools(calls, timelines); // groups only for this batch
    if (grouped.length === 0) return;

    const earliestTs = Math.min(...calls.map(tr => tr.timestamp_start || targetMessage.timestamp));

    targetMessage.displayableEvents!.push({
      id: `tcb-${batchKey}`,
      type: 'tool_call_block',
      timestamp: earliestTs,
      data: { groupedToolResponses: grouped },
    });
  });
}

export function useChatApiAndStream({
  messages,
  isLoading,
  isRetrying,
  subAgentTimelines,
  addToolCallPlaceholder,
  updateToolResponse,
  updateSubAgentContent,
  updateToolProgress,
  clearToolState,
  thinkingState,
  plannerState,
  reflectionState,
  indicatorState,
}: UseChatApiAndStreamOptions) {
  
  // Initialize the chunk utilities
  const {
    isPlanningChunk,
    isThinkingChunk,
    isReflectionChunk,
    getAgentDisplayName,
    getErrorInfo
  } = useChunkUtils();

  const toolStore = useToolStore(); // Get store instance

  // --- REMOVED Local State for activeToolCallInfo, plannerState, thinkingState ---
  // const activeToolCallInfo = ref<{ name: string; iconComponent: any | null } | null>(null); // REMOVED
  // const plannerState = reactive({ ... }); // REMOVED
  // const thinkingState = reactive({ ... }); // REMOVED

  // --- These refs are part of indicator update logic, keep them if setIndicator stays here ---
  const pendingIndicatorTimeoutId = ref<ReturnType<typeof setTimeout> | null>(null);
  
  const hasFinalContentStarted = ref(false); 
  const retryCount = ref(0); 
  const activePrimaryToolCalls = reactive(new Set<string>()); 

  // Helper functions for unified DisplayableTimelineEvent management
  const findStageEvent = (message: Message, eventType: 'planning_summary' | 'thinking_summary' | 'reflection_summary'): DisplayableTimelineEvent | undefined => {
    // Find the most recent event of the given type (highest timestamp)
    const events = message.displayableEvents?.filter(event => event.type === eventType);
    if (!events || events.length === 0) return undefined;
    
    // Return the event with the highest timestamp (most recent)
    return events.reduce((latest, current) => 
      current.timestamp > latest.timestamp ? current : latest
    );
  };

  const createStreamingStageEvent = (message: Message, eventType: 'planning_summary' | 'thinking_summary' | 'reflection_summary', id: string, timestamp: number) => {
    if (!message.displayableEvents) {
      message.displayableEvents = [];
    }
    
    const stageEvent: DisplayableTimelineEvent = {
      id,
      type: eventType,
      timestamp,
      data: {
        streamingContent: '',
        isStreaming: true
      } as StreamingStageData
    };
    
    message.displayableEvents.push(stageEvent);
    return stageEvent;
  };

  const updateStreamingContent = (stageEvent: DisplayableTimelineEvent, content: string) => {
    const data = stageEvent.data as StreamingStageData;
    data.streamingContent = (data.streamingContent || '') + content;
  };

  const finalizeStageEvent = (stageEvent: DisplayableTimelineEvent, result: any) => {
    const data = stageEvent.data as StreamingStageData;
    data.finalResult = result;
    data.isStreaming = false;
  };

  // --- Constants moved from ChatInterface ---
  const MAX_BUFFER_SIZE = 10 * 1024 * 1024; // Increased to 10MB for very long conversations
  const BUFFER_WARNING_SIZE = 5 * 1024 * 1024; // Warn at 5MB

  // --- Tracking for thinking indicator timing ---
  const thinkingIndicatorStartTime = ref<number | null>(null);
  const MIN_THINKING_DISPLAY_DURATION = 0; // NO DELAYS - immediate responsiveness for content
  const initialThinkingDisplayUntil = ref<number | null>(null); // ADDED: To enforce initial "Thinking..." display

  // --- Refined Indicator Logic --- ADAPTED to use indicatorState
  const setIndicator = (activityName: string | null, icon: string | null = null) => {
    const now = Date.now();

    // If we are trying to set a new non-Thinking status while initial Thinking should be enforced
    if (MIN_THINKING_DISPLAY_DURATION > 0 && // Only apply delays if we have a minimum duration
        initialThinkingDisplayUntil.value && 
        now < initialThinkingDisplayUntil.value && 
        activityName && 
        !activityName.includes('Thinking') && 
        indicatorState.name && indicatorState.name.includes('Thinking') // Ensure current is actually Thinking
    ) {
        const delay = initialThinkingDisplayUntil.value - now;
        console.log(`[DEBUG TIMING] Deferring indicator change from '${indicatorState.name}' to '${activityName}' for ${delay}ms due to initial Thinking period.`);
        setTimeout(() => {
            // Only set if "Thinking..." is still the current one (or was the one being enforced) 
            // and the planned override is still relevant.
            // This check helps avoid race conditions if multiple updates were scheduled.
            if (indicatorState.name && indicatorState.name.includes('Thinking') && initialThinkingDisplayUntil.value) { 
                 console.log(`[DEBUG TIMING] Delayed applying new indicator: ${activityName} after initial Thinking period.`);
                 setIndicator(activityName, icon); // Recursive call, but initialThinkingDisplayUntil condition should now be false or this path not taken
            }
        }, delay);
        return; // Don't change the indicator yet, let "Thinking..." persist
    }

    // Reset the override if we are past its time or it's no longer relevant
    if (initialThinkingDisplayUntil.value && now >= initialThinkingDisplayUntil.value) {
        initialThinkingDisplayUntil.value = null;
    }

    if (!activityName) { // Clearing the indicator
      indicatorState.activity = null;
      indicatorState.name = null;
      indicatorState.iconComponent = null;
      thinkingIndicatorStartTime.value = null; // Reset timing for general MIN_THINKING_DISPLAY_DURATION
      initialThinkingDisplayUntil.value = null; // Clear specific override too
      console.log('→ Cleared indicator');
      return;
    }

    // Determine if this is an attempt to START an initial "Thinking..." phase
    // This is typically called from ChatInterface.vue with icon 'thinking_start'
    // Or from handleStreamChunk if a 'thinking_start' chunk arrives when no thinking was active.
    const isStartingInitialThinking = activityName.includes('Thinking') && 
                                    (icon === 'thinking_start' || !thinkingIndicatorStartTime.value);

    if (isStartingInitialThinking && !initialThinkingDisplayUntil.value && MIN_THINKING_DISPLAY_DURATION > 0) { // Only set override if not already in an override period and we have a delay
        console.log(`[DEBUG TIMING] Initial "Thinking..." detected. Enforcing ${MIN_THINKING_DISPLAY_DURATION}ms display.`);
        if (!thinkingIndicatorStartTime.value) thinkingIndicatorStartTime.value = now; // Set general thinking start time
        initialThinkingDisplayUntil.value = now + MIN_THINKING_DISPLAY_DURATION;
    } else if (activityName.includes('Thinking') && !thinkingIndicatorStartTime.value) {
        // A thinking chunk arrived, but not necessarily the "initial" one we want to enforce display for.
        // Still, track its start for the general clearIndicatorWithTiming logic.
        thinkingIndicatorStartTime.value = now;
    }

    // Determine the icon component
    let iconComponent = null;
    if (icon) {
      iconComponent = getIconComponent(icon);
    } else {
      if (activityName.includes('Thinking') || activityName.includes('thinking')) {
        iconComponent = SparklesIcon;
      } else if (activityName.includes('Planning') || activityName.includes('planning')) {
        iconComponent = SparklesIcon;
      } else if (activityName.includes('Reflection') || activityName.includes('reflection')) {
        iconComponent = SparklesIcon;
      } else if (activityName.toLowerCase().includes('agent')) {
        iconComponent = CpuChipIcon;
      } else {
        iconComponent = BeakerIcon;
      }
    }

    indicatorState.activity = activityName as StreamChunk['type']; // Ensure type compatibility
    indicatorState.name = activityName;
    indicatorState.iconComponent = iconComponent;
    
    console.log('→ Set indicator:', { name: activityName, icon, iconComponent: iconComponent?.name });
  };



  // Freeze status line with plain text (no icon, no shimmer)
  const freezeStatusLine = () => setIndicator('Thought for a few seconds', 'default');

  // --- Stream Processing Logic ---
  const handleStreamChunk = (data: StreamChunk, targetMessage: Message) => {
      // --- Universal Placeholder Creation (STEP 1) ---
      // This is the new, architecturally correct location.
      // Every tool call, regardless of level, must have its reactive placeholder created first.
      if (data.type === 'tool_start') {
        addToolCallPlaceholder(targetMessage, data);
      }

      // --- Enhanced routing logic ---
      const executionLevel = data.execution_level || 'master_agent';
      const agentName = getAgentName(data);
      const parentCallId = data.parent_call_id;
      
      // Initialize displayableEvents if it doesn't exist
      if (!targetMessage.displayableEvents) {
        targetMessage.displayableEvents = [];
      }

      // Temporary store for tool calls being processed for the current message
      // This might need to be managed within the targetMessage or a companion reactive map if calls can interleave extensively
      // For now, let's assume a simpler per-message temporary store if not too complex.
      // Alternatively, `targetMessage.toolResponses` can serve as this temporary store before being finalized into `displayableEvents`.
      // Let's refine `targetMessage.toolResponses` to ensure it has all necessary fields including `tool_request_batch_id`.

      // --- Chunk Routing ---
      // Determine if chunk belongs to a sub-agent timeline or the main message body.
      // A chunk belongs to a sub-agent if it has a `parent_call_id`, which links it
      // to the master agent's tool call that invoked the sub-agent.
      const isSubAgentChunk = !!parentCallId;

      if (isSubAgentChunk) {
        // Route to sub-agent timeline handler
        updateSubAgentContent(targetMessage, data);
      } else {
          console.log(`[DEBUG ROUTING] Routing ${data.type} chunk from ${agentName} to main handler`);
          switch (data.type) {
              case 'stream_start':
                  targetMessage.timestamp = data.timestamp ? new Date(data.timestamp).getTime() : Date.now();
                  console.log(`[API Stream] ${data.type} chunk processed, message timestamp set to: ${targetMessage.timestamp}`);
                  break;
              case 'stream_end':
                  // Finalize tool_call_block events from targetMessage.toolResponses
                  refreshToolCallBlock(targetMessage, subAgentTimelines);
                  // Sort all displayable events by timestamp finally
                  targetMessage.displayableEvents?.sort((a, b) => a.timestamp - b.timestamp);
                  console.log(`[API Stream] ${data.type} chunk processed, displayableEvents finalized and sorted.`);
                  // Freeze the status line for this message (no icon/shimmer)
                  freezeStatusLine();
                  break;

              case 'content':
                  const contentChunk = data as ContentChunk;
                  
                  // Check if this content chunk belongs to a tool (has tool_call_id)
                  if (contentChunk.tool_call_id) {
                      console.log(`[DEBUG ROUTING] Content chunk with tool_call_id ${contentChunk.tool_call_id} - routing to updateSubAgentContent`);
                      updateSubAgentContent(targetMessage, data);
                  } else if (contentChunk.role === 'assistant' && agentName === PRIMARY_AGENT_NAME) {
                      if (contentChunk.content) { // Ensure content is not empty or null
                          // Master agent content = intermediate result (blue)
                          targetMessage.displayableEvents!.push({
                              id: `intermediate-${contentChunk.chunk_id || Date.now()}`,
                              type: 'intermediate_result',
                              timestamp: new Date(contentChunk.timestamp!).getTime(),
                              data: { text: contentChunk.content, originalChunkId: contentChunk.chunk_id },
                          });
                          // Still update the main content field for final accumulation
                          targetMessage.content += contentChunk.content;
                          hasFinalContentStarted.value = true;
                      }
                      // IMMEDIATE indicator clear when content arrives - NO DELAYS for content!
                      if (activePrimaryToolCalls.size === 0) {
                          setIndicator(null); // Direct clear, no timing delays for content
                      }
                  } else {
                      // Content not for master assistant or not role=assistant, might be tool content for sub-agent handled elsewhere
                      console.log(`[API Stream] Skipping content chunk: role=${contentChunk.role}, agent=${agentName}`);
                  }
                  break;

              case 'agent_response_final':
                  // Master agent final response = final result (green)
                  const agentFinalChunk = data as import('@/types/api').AgentResponseFinalChunk;
                  if (agentFinalChunk.content && agentName === PRIMARY_AGENT_NAME) {
                      targetMessage.displayableEvents!.push({
                          id: `final-result-${agentFinalChunk.chunk_id || Date.now()}`,
                          type: 'final_result',
                          timestamp: new Date(agentFinalChunk.timestamp!).getTime(),
                          data: { text: agentFinalChunk.content, originalChunkId: agentFinalChunk.chunk_id },
                      });
                      console.log(`[API Stream] Master agent final result processed`);
                  }
                  break;

              case 'tool_start':
                  const tsChunk = data as ToolStartChunk;
                  // The placeholder is now created universally above. We just handle UI updates here.
                  const existingToolResponse = targetMessage.toolResponses?.find(tr => tr.tool_call_id === tsChunk.tool_call_id);
                  if (existingToolResponse && tsChunk.execution_level !== 'sub_agent') {
                      activePrimaryToolCalls.add(tsChunk.tool_call_id);
                  } 
                  // Ensure tool block appears/updates for top-level calls
                  refreshToolCallBlock(targetMessage, subAgentTimelines);

                  // --- Status line update for master-agent tools ---
                  if (tsChunk.execution_level !== 'sub_agent') {
                      const runningName = tsChunk.tool_name || 'tool';
                      setIndicator(`Running ${runningName}…`, 'tool');
                  }
                  break;

              case 'tool_end':
                  const teChunk = data as ToolEndChunk;
                  updateToolResponse(targetMessage, teChunk);
                  if (teChunk.tool_call_id && activePrimaryToolCalls.has(teChunk.tool_call_id)) {
                     activePrimaryToolCalls.delete(teChunk.tool_call_id);
                  }
                  // Mark the specific toolResponse with its end timestamp
                  const endedToolResponse = targetMessage.toolResponses?.find(tr => tr.tool_call_id === teChunk.tool_call_id);
                  if (endedToolResponse) {
                      endedToolResponse.timestamp_end = teChunk.timestamp ? new Date(teChunk.timestamp).getTime() : Date.now();
                  }
                  refreshToolCallBlock(targetMessage, subAgentTimelines);

                  // IMMEDIATE indicator clear when tools finish - NO DELAYS for content!
                  if (teChunk.execution_level !== 'sub_agent' && activePrimaryToolCalls.size === 0) {
                      setIndicator(null); // Direct clear, no timing delays for content
                  }
                  break;

              case 'tool_progress':
                  // This is now correctly handled for master agent tools.
                  updateToolProgress(targetMessage, data);
                  // We need to refresh the tool block to show the progress update
                  refreshToolCallBlock(targetMessage, subAgentTimelines);
                  console.log(`[API Stream] Tool progress chunk processed for tool_call_id: ${(data as any).tool_call_id}`);
                  break;
            
              case 'planning_result':
                  const planResultChunk = data as PlanningResultChunk;
                  // Find and update existing planning_summary event created by planning_start
                  const existingPlanEvent = findStageEvent(targetMessage, 'planning_summary');
                  if (existingPlanEvent) {
                      // Finalize with result data (keep original start timestamp)
                      finalizeStageEvent(existingPlanEvent, planResultChunk.result);
                  } else {
                      // Fallback: create new event if somehow missing (shouldn't happen normally)
                      targetMessage.displayableEvents!.push({
                          id: `plan-${planResultChunk.call_id}-${planResultChunk.timestamp}`,
                          type: 'planning_summary',
                          timestamp: new Date(planResultChunk.timestamp!).getTime(),
                          data: {
                              finalResult: planResultChunk.result,
                              isStreaming: false
                          } as StreamingStageData
                      });
                  }
                  // Cleanup planner state
                  plannerState.isPlanning = false;
                  break;

              case 'thinking_result':
                  const thinkResultChunk = data as ThinkingResultChunk;
                  // Find and update existing thinking_summary event created by thinking_start
                  const existingThinkEvent = findStageEvent(targetMessage, 'thinking_summary');
                  if (existingThinkEvent) {
                      // Finalize with result data (keep original start timestamp)
                      finalizeStageEvent(existingThinkEvent, thinkResultChunk.result);
                  } else {
                      // Fallback: create new event if somehow missing (shouldn't happen normally)
                      targetMessage.displayableEvents!.push({
                          id: `think-${thinkResultChunk.call_id}-${thinkResultChunk.timestamp}`,
                          type: 'thinking_summary',
                          timestamp: new Date(thinkResultChunk.timestamp!).getTime(),
                          data: {
                              finalResult: thinkResultChunk.result,
                              isStreaming: false
                          } as StreamingStageData
                      });
                  }
                  // Cleanup thinking state
                  thinkingState.isActive = false;
                  break;

              case 'reflection_start':
                  const reflectStartChunk = data as ReflectionStartChunk;
                  const reflectionStartTs = reflectStartChunk.timestamp ? new Date(reflectStartChunk.timestamp).getTime() : Date.now();
                  
                  // Create streaming reflection event immediately
                  createStreamingStageEvent(
                      targetMessage, 
                      'reflection_summary',
                      `reflect-${reflectStartChunk.call_id}-${reflectStartChunk.timestamp}`,
                      reflectionStartTs
                  );
                  
                  setIndicator('Reflecting...', data.type);
                  reflectionState.isReflecting = true;
                  reflectionState.accumulatedCritiqueText = "";
                  reflectionState.accumulatedRefinementText = "";
                  reflectionState.error = null;
                  break;

              case 'reflection_critique_data':
                  const critDataChunk = data as ReflectionCritiqueDataChunk;
                  if (reflectionState.isReflecting) { 
                      reflectionState.accumulatedCritiqueText += critDataChunk.content || "";
                      // Update streaming content in DisplayableTimelineEvent
                      const reflectionEvent = findStageEvent(targetMessage, 'reflection_summary');
                      if (reflectionEvent) {
                          updateStreamingContent(reflectionEvent, critDataChunk.content || "");
                      }
                  }
                  break;
              case 'reflection_refinement_data':
                  const refineDataChunk = data as ReflectionRefinementDataChunk;
                  if (reflectionState.isReflecting) { 
                      reflectionState.accumulatedRefinementText += refineDataChunk.content || "";
                      // Update streaming content in DisplayableTimelineEvent
                      const reflectionEvent = findStageEvent(targetMessage, 'reflection_summary');
                      if (reflectionEvent) {
                          updateStreamingContent(reflectionEvent, refineDataChunk.content || "");
                      }
                  }
                  break;
              case 'reflection_end':
                  reflectionState.isReflecting = false;
                  break;
              
              case 'reflection_result':
                  const reflectResultChunk = data as ReflectionResultChunk;
                  // Find and finalize existing reflection_summary event created by reflection_start
                  const existingReflectEvent = findStageEvent(targetMessage, 'reflection_summary');
                  if (existingReflectEvent) {
                      // Finalize with result data (keep original start timestamp)
                      finalizeStageEvent(existingReflectEvent, reflectResultChunk.result);
                  } else {
                      // Fallback: create new event if somehow missing (shouldn't happen normally)
                      targetMessage.displayableEvents!.push({
                          id: `reflect-${reflectResultChunk.call_id}-${reflectResultChunk.timestamp}`,
                          type: 'reflection_summary',
                          timestamp: reflectResultChunk.timestamp ? new Date(reflectResultChunk.timestamp).getTime() : Date.now(),
                          data: {
                              finalResult: reflectResultChunk.result,
                              isStreaming: false
                          } as StreamingStageData
                      });
                  }
                  // Cleanup reflection state
                  reflectionState.isReflecting = false;
                  break;

              // Cases for *_start and *_data for cognitive phases for Master Agent:
              // Create DisplayableTimelineEvent immediately on *_start (for responsive UX), update on *_result
              case 'planning_start':
                  console.log("[API Stream] Primary agent planning_start");
                  const planStartChunk = data as PlanningStartChunk;
                  const planStartTs = planStartChunk.timestamp ? new Date(planStartChunk.timestamp).getTime() : Date.now();
                  
                  // Create streaming planning event immediately
                  createStreamingStageEvent(
                      targetMessage, 
                      'planning_summary',
                      `plan-${planStartChunk.call_id}-${planStartChunk.timestamp}`,
                      planStartTs
                  );
                  
                  setIndicator('Planning...', data.type);
                  plannerState.isPlanning = true; 
                  plannerState.accumulatedPlanText = ""; 
                  plannerState.error = null;
                  break;
              case 'planning_data':
                  const planDataChunk = data as PlanningDataChunk;
                  if (plannerState.isPlanning) { 
                      plannerState.accumulatedPlanText += planDataChunk.content || "";
                      // Update streaming content in DisplayableTimelineEvent
                      const planningEvent = findStageEvent(targetMessage, 'planning_summary');
                      if (planningEvent) {
                          updateStreamingContent(planningEvent, planDataChunk.content || "");
                      }
                  }
                  break;
              case 'planning_end':
                  plannerState.isPlanning = false;
                  break;
              case 'thinking_start':
                  const thinkStartChunk = data as ThinkingStartChunk;
                  const thinkStartTs = thinkStartChunk.timestamp ? new Date(thinkStartChunk.timestamp).getTime() : Date.now();
                  
                  // Create streaming thinking event immediately
                  createStreamingStageEvent(
                      targetMessage, 
                      'thinking_summary',
                      `think-${thinkStartChunk.call_id}-${thinkStartChunk.timestamp}`,
                      thinkStartTs
                  );
                  
                  setIndicator('Thinking...', data.type); 
                  thinkingState.isActive = true; 
                  thinkingState.accumulatedText = ""; 
                  thinkingState.error = null;
                  break;
              case 'thinking_data':
                  const thinkDataChunk = data as ThinkingDataChunk;
                  if (thinkingState.isActive) { 
                      thinkingState.accumulatedText += thinkDataChunk.content || "";
                      // Update streaming content in DisplayableTimelineEvent
                      const thinkingEvent = findStageEvent(targetMessage, 'thinking_summary');
                      if (thinkingEvent) {
                          updateStreamingContent(thinkingEvent, thinkDataChunk.content || "");
                      }
                  }
                  break;
              case 'thinking_end':
                  thinkingState.isActive = false;
                  break;
              case 'error':
                  const errorInfo = getErrorInfo(data);
                  if (errorInfo) {
                      console.log(`[API Stream] Error: ${errorInfo.message}`);
                      
                      // Handle planning errors
                      if (plannerState.isPlanning) {
                          plannerState.error = { message: errorInfo.message, type: errorInfo.type };
                          // Update planning event with error state
                          const planningEvent = findStageEvent(targetMessage, 'planning_summary');
                          if (planningEvent) {
                              const data = planningEvent.data as StreamingStageData;
                              data.error = errorInfo.message;
                              data.isError = true;
                              data.isStreaming = false;
                          }
                          plannerState.isPlanning = false;
                      }
                      
                      // Handle thinking errors
                      if (thinkingState.isActive) {
                          thinkingState.error = errorInfo.message;
                          // Update thinking event with error state
                          const thinkingEvent = findStageEvent(targetMessage, 'thinking_summary');
                          if (thinkingEvent) {
                              const data = thinkingEvent.data as StreamingStageData;
                              data.error = errorInfo.message;
                              data.isError = true;
                              data.isStreaming = false;
                          }
                          thinkingState.isActive = false;
                      }
                      
                      // Handle tool-specific errors
                      if (errorInfo.toolCallId && targetMessage.toolResponses) {
                          const toolResponse = targetMessage.toolResponses.find(tr => tr.tool_call_id === errorInfo.toolCallId);
                          if (toolResponse) {
                              toolResponse.status = 'error';
                              toolResponse.error = errorInfo.message;
                              toolResponse.error_type = errorInfo.type;
                          }
                      }
                      
                      setIndicator('Error occurred', null);
                  }
                  break;

              case 'status':
                  const statusChunk = data as StatusChunk;
                  console.log(`[API Stream] Status (${statusChunk.level}): ${statusChunk.content}`);
                  break;

              case 'system':
                  // Handle system chunks
                  console.log(`[API Stream] System chunk processed`);
                  break;

              default:
                  console.log(`[API Stream] Unhandled chunk type for master agent displayableEvents: ${data.type}`);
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
                   console.error('[API Stream] Error parsing chunk:', e.message, 'Raw line start:', line.substring(0, 30)); // Made less verbose
              }
          }
      }
      return buffer;
  };

  // Helper to generate unique IDs (if you don't have one already)
  // You can use a more robust UUID library like `uuid` if preferred.
  const generateMsgId = () => `msg_${Date.now()}_${Math.random().toString(36).substring(2, 7)}`;

  // --- Main API Call Logic --- MODIFIED SIGNATURE AND LOGIC
  const sendMessage = async (userMessageContent: string, assistantMessageId: string) => {
      // userMessageContent is now passed as a parameter
      if (!userMessageContent.trim()) return; // Still good to check

      hasFinalContentStarted.value = false;
      clearToolState();
      
      // indicatorState, isLoading are already set by the calling component (ChatInterface.vue)
      // setIndicator('Thinking...', 'thinking_start'); // This is now done in ChatInterface
      // isLoading.value = true; // This is now done in ChatInterface
      
      const currentMessagesCount = messages.value.length;
      // History should be messages up to the new user message and its assistant placeholder.
      // Since ChatInterface adds [User, AssistantPlaceholder], history is up to currentMessagesCount - 2.
      const historyForBackend = messages.value.slice(0, currentMessagesCount > 1 ? currentMessagesCount - 2 : 0).map(msg => ({ 
          role: msg.role, 
          content: msg.content,
          tool_calls: msg.tool_calls || undefined 
      }));
      
      // newMessage.value = ''; // This is now done in ChatInterface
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

              const response = await fetch('/api/agent', {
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
                                  // DEBUG && if(buffer.trim()) console.warn("[API Stream] Final unprocessed buffer:", buffer.substring(0,30));
                              }
                              // PERSIST subAgentTimelines to the message
                              if (Object.keys(subAgentTimelines).length > 0) {
                                  try {
                                      assistantMessageReactive.subAgentTimelines = JSON.parse(JSON.stringify(subAgentTimelines));
                                      console.log(`[API Stream] Persisted subAgentTimelines for message ${assistantMessageReactive.id}`, assistantMessageReactive.subAgentTimelines);
                                  } catch (cloneError) {
                                      console.error("[API Stream] Error cloning subAgentTimelines for persistence:", cloneError);
                                      // Fallback: store a reference, though this is not ideal for historical state
                                      // assistantMessageReactive.subAgentTimelines = subAgentTimelines; 
                                  }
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
                  if (!hasFinalContentStarted.value && indicatorState.name !== null && activePrimaryToolCalls.size === 0) { // If a tool was active but no content came after
                      setIndicator(null, null); 
                  }
              } else { // Non-streaming response
                  console.log('[DEBUG] Entering non-streaming branch');
                  const data: AgentResponse = await response.json();
                  console.log('[DEBUG] Non-streaming response data:', data);

                  // --- Build displayableEvents for non-streaming path ---
                  if (!assistantMessageReactive.displayableEvents) {
                    assistantMessageReactive.displayableEvents = [];
                  }

                  const nowTs = Date.now();

                  // 1. Content (if any)
                  if (data.content && data.content.trim() !== '') {
                    assistantMessageReactive.displayableEvents.push({
                      id: `cs-${generateMsgId()}`,
                      type: 'content_segment',
                      timestamp: nowTs,
                      data: { text: data.content },
                    });
                    assistantMessageReactive.content = data.content;
                  }

                  // 2. Tool results (if any)
                  if (Array.isArray(data.tool_results) && data.tool_results.length > 0) {
                    // Map backend ToolResponse to DisplayToolResponse-like objects
                    const toolResponsesNonStream: DisplayToolResponse[] = data.tool_results.map((tr) => ({
                      id: tr.call_id,
                      name: tr.name,
                      tool_call_id: tr.call_id,
                      arguments: {},
                      result: tr.result,
                      error: tr.error || null,
                      error_type: tr.error_type || null,
                      status: tr.error ? 'error' : 'completed',
                      execution_context: {
                        conversation_id: '',
                        message_id: '',
                        run_id: '',
                        call_id: tr.call_id,
                        agent_name: 'MasterAgent',
                        execution_level: 'standard_tool',
                      },
                      timestamp_start: nowTs,
                      timestamp_end: nowTs,
                    } as unknown as DisplayToolResponse));

                    const grouped = computeGroupedTools(toolResponsesNonStream, subAgentTimelines);

                    assistantMessageReactive.displayableEvents.push({
                      id: `tcb-${assistantMessageReactive.id}-${nowTs}`,
                      type: 'tool_call_block',
                      timestamp: nowTs,
                      data: { groupedToolResponses: grouped },
                    });
                  }

                  // Ensure chronological order
                  assistantMessageReactive.displayableEvents.sort((a, b) => a.timestamp - b.timestamp);

                  setIndicator(null, null); // Clear indicator after non-streaming response
              }
              isRetrying.value = false; // Reset retry state on success
          } catch (error: unknown) {
               // ... (error handling logic) ...
               // Make sure to set isLoading.value = false in error paths too, after retries are exhausted.
               const placeholderIndex = messages.value.findIndex(m => m.id === assistantMessageId);
               if (placeholderIndex > -1 && messages.value[placeholderIndex].content === '' && (!messages.value[placeholderIndex].toolResponses || messages.value[placeholderIndex].toolResponses?.length === 0)) {
                    messages.value.splice(placeholderIndex, 1); 
               }
              // ... (retry logic) ...
              // else { isLoading.value = false; ... }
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
      
      if (!isLoading.value && !isRetrying.value) {
        if (activePrimaryToolCalls.size === 0 && !plannerState.isPlanning && !thinkingState.isActive && !reflectionState.isReflecting) {
          console.log('Final check: Freezing status line.');
          freezeStatusLine();
        }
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
          // Use extended timeout for all tool retries since any tool can be long-running
          const retryTimeout = 1800000; // 30 minutes timeout for all retries
          console.log(`[DEBUG] Retrying ${toolResponse.name} - using ${retryTimeout/1000}s timeout`);

          const response = await fetch('/api/retry-tool', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                  tool_call_id: toolResponse.tool_call_id,
                  execution_id: toolResponse.execution_id,
                  name: toolResponse.name,
                  arguments: toolResponse.arguments
              }),
              signal: AbortSignal.timeout(retryTimeout)
          });
          if (!response.ok) {
              let detail = 'Retry request failed'; try { const d = await response.json(); detail = d.detail || `Status: ${response.status}`; } catch { detail = `Status: ${response.status}`; } throw new Error(detail);
          }
          const result = await response.json();
          toolResponse.result = result.result; // Assuming { result: ... }
          toolResponse.status = 'completed';
      } catch (error: unknown) {
           console.error('[API Retry] Tool retry failed:', error);
          let errMsg = 'Unknown error'; if (error instanceof Error) errMsg = error.message; else if (typeof error === 'string') errMsg = error;
          toolResponse.result = `Retry attempt ${toolResponse.retryCount} failed: ${errMsg}`;
          toolResponse.status = 'error';
      }
  };

  // --- Utility Functions ---
  const copyToClipboard = async (text: string) => {
      try {
          await navigator.clipboard.writeText(text);
           console.log('[Util] Copied to clipboard');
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
           console.error('[Util] Error pretty printing:', e); return '[Error displaying]';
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
    // REMOVED activeToolCallInfo, plannerState from return as they are now managed by useChatState
    hasFinalContentStarted, // This is local display logic state
    sendMessage, 
    retryToolCall,
    copyToClipboard,
    prettyPrint,
    setIndicator, // Add this for immediate thinking indicator on submit
    clearPendingIndicator: () => {
        if (pendingIndicatorTimeoutId.value) {
            clearTimeout(pendingIndicatorTimeoutId.value);
            pendingIndicatorTimeoutId.value = null;
        }
        // activePrimaryToolCalls.clear(); // Decide if clearing this here makes sense or only on new message / stream end
    },
    freezeStatusLine,
  };
}
