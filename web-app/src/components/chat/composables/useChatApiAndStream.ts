import { ref, reactive, type Ref, type UnwrapNestedRefs } from 'vue';
// Import types
import type { Message, DisplayToolResponse, GroupedToolResponse, IndicatorState } from './useChatState';
import type { 
  StreamChunk, 
  AgentResponse,
  ContentChunk,
  ToolStartChunk,
  ToolEndChunk,
  ErrorChunk,
  StreamStartChunk,
  StreamEndChunk,
  // Updated chunk interfaces that match new backend structure
  PlanningStartChunk, 
  PlanningDataChunk,
  PlanningResultChunk,
  PlanningEndChunk,
  ThinkingStartChunk,
  ThinkingDataChunk,
  ThinkingResultChunk,
  ThinkingEndChunk,
  ReflectionStartChunk,
  ReflectionCritiqueDataChunk,
  ReflectionRefinementDataChunk,
  ReflectionResultChunk,
  ReflectionEndChunk,
  SubAgentStartChunk,
  SubAgentStepChunk,
  SubAgentEndChunk,
  SubAgentFinalResponseChunk,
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
import { CalculatorIcon, CloudIcon, RectangleGroupIcon, BeakerIcon, CpuChipIcon } from '@heroicons/vue/24/solid'; // Keep relevant icons
// *** Import CommandLineIcon ***
import { CommandLineIcon } from '@heroicons/vue/24/outline'; // Keep relevant icons
// Import cognitive phase result types that are used as data for DisplayableTimelineEvent
import type { PlanResult, ThinkingResult, ReflectionResult } from './useToolStateandLogic';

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

  const topLevel = toolResponses.filter(tr => !tr.parent_tool_call_id && tr.execution_context?.agent_name === PRIMARY_AGENT_NAME);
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
    getConversationId,
    getMessageId,
    getCallId,
    getRunId,
    isToolChunk,
    isPlanningChunk,
    isThinkingChunk,
    isReflectionChunk,
    isSubAgentChunk,
    isContentChunk,
    isErrorChunk,
    isStatusChunk,
    getAgentDisplayName,
    getErrorInfo
  } = useChunkUtils();

  const toolStore = useToolStore(); // Get store instance

  // --- REMOVED Local State for activeToolCallInfo, plannerState, thinkingState ---
  // const activeToolCallInfo = ref<{ name: string; iconComponent: any | null } | null>(null); // REMOVED
  // const plannerState = reactive({ ... }); // REMOVED
  // const thinkingState = reactive({ ... }); // REMOVED

  // --- These refs are part of indicator update logic, keep them if setIndicator stays here ---
  const lastIndicatorUpdateTime = ref<number>(0);
  const pendingIndicatorTimeoutId = ref<ReturnType<typeof setTimeout> | null>(null);
  
  const hasFinalContentStarted = ref(false); 
  const retryCount = ref(0); 
  const activePrimaryToolCalls = reactive(new Set<string>()); 

  const ensureReflectionDetails = (message: Message) => {
      if (!message.reflectionDetails) {
          message.reflectionDetails = {
              isExpanded: false,
              status: 'pending',
              error: null,
              critiqueText: '',
              refinementText: '',
              timestamp: Date.now() // Add timestamp for chronological ordering
          };
      }
  };

  // --- Constants moved from ChatInterface ---
  const MIN_INDICATOR_DISPLAY_MS = 800; // Standardized to match ChatMessageDisplay
  const MAX_BUFFER_SIZE = 1024 * 1024;
  const MAX_RETRIES = 3;
  const RETRY_DELAYS = [1000, 3000, 5000];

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

  // Helper to clear indicator with timing logic
  const clearIndicatorWithTiming = () => {
    console.log('[DEBUG TIMING] clearIndicatorWithTiming called');
    console.log('[DEBUG TIMING] thinkingIndicatorStartTime.value:', thinkingIndicatorStartTime.value);
    
    // If thinking indicator was shown and hasn't been displayed long enough, delay clearing
    if (MIN_THINKING_DISPLAY_DURATION > 0 && thinkingIndicatorStartTime.value) {
      const elapsed = Date.now() - thinkingIndicatorStartTime.value;
      console.log('[DEBUG TIMING] Elapsed time since thinking started:', elapsed, 'ms');
      console.log('[DEBUG TIMING] Minimum display duration:', MIN_THINKING_DISPLAY_DURATION, 'ms');
      
      if (elapsed < MIN_THINKING_DISPLAY_DURATION) {
        const remainingTime = MIN_THINKING_DISPLAY_DURATION - elapsed;
        console.log(`[DEBUG TIMING] → Delaying indicator clear by ${remainingTime}ms to meet minimum display time`);
        setTimeout(() => {
          console.log('[DEBUG TIMING] → Delayed clear timeout fired');
          setIndicator(null);
        }, remainingTime);
        return;
      } else {
        console.log('[DEBUG TIMING] → Minimum time has passed, clearing immediately');
      }
    } else {
      console.log('[DEBUG TIMING] → No minimum duration or no thinking indicator tracked - clearing immediately');
    }
    
    // Clear immediately if minimum time has passed or no thinking indicator was active
    console.log('[DEBUG TIMING] → Clearing indicator immediately');
    setIndicator(null);
  };

  // Freeze status line with plain text (no icon, no shimmer)
  const freezeStatusLine = () => setIndicator('Thought for a few seconds', 'default');

  // --- Stream Processing Logic ---
  const handleStreamChunk = (data: StreamChunk, targetMessage: Message) => {
      // --- Enhanced routing logic (STEP 1) ---
      const executionLevel = data.execution_level || 'master_agent';
      const agentName = data.agent_name || 'Unknown';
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

      const routeToUpdateSubAgentContent = 
        agentName !== PRIMARY_AGENT_NAME && agentName !== 'Unknown' ||
        (data.type === 'tool_start' || data.type === 'tool_end') && parentCallId ||
        (data.type === 'tool_progress' && data.tool_call_id); // Route tool progress to tool containers

      DEBUG && console.log(`[API Stream] Chunk type: ${data.type}, ExecutionLevel: ${executionLevel}, Agent: ${agentName}, ParentCallId: ${parentCallId}, routeToUpdateSubAgentContent: ${routeToUpdateSubAgentContent}`);

      if (routeToUpdateSubAgentContent) {
          console.log(`[DEBUG ROUTING] Routing ${data.type} chunk from ${agentName} to updateSubAgentContent`);
          updateSubAgentContent(targetMessage, data);
          
          // Handle tool progress specifically
          if (data.type === 'tool_progress') {
              console.log(`[DEBUG ROUTING] Also routing tool_progress chunk to updateToolProgress`);
              updateToolProgress(targetMessage, data);
          }
          
          // Indicator logic for sub-agent's internal phases
          if (data.agent_name && data.agent_name !== PRIMARY_AGENT_NAME) {
              const subAgentDisplayName = getAgentDisplayName(data);
              if (data.type === 'tool_start' && 'tool_name' in data) {
                  const toolName = (data as ToolStartChunk).tool_name || 'tool';
                  setIndicator(`Running ${toolName}…`, 'tool');
              } else if (data.type === 'tool_end') {
                  // When that tool finishes, revert indicator back to executing the sub-agent itself
                  setIndicator(`Executing ${subAgentDisplayName}…`, 'sub_agent_icon');
              }
              if (isThinkingChunk(data)) {
                  if (data.type === 'thinking_start') setIndicator(`Thinking (${subAgentDisplayName})...`, 'thinking_start');
                  else if (data.type === 'thinking_end') setIndicator(`Executing ${subAgentDisplayName}...`, 'sub_agent_icon'); 
              } else if (isReflectionChunk(data)) {
                  if (data.type === 'reflection_start') setIndicator(`Reflecting (${subAgentDisplayName})...`, 'thinking_start');
                  else if (data.type === 'reflection_end') setIndicator(`Executing ${subAgentDisplayName}...`, 'sub_agent_icon');
              } else if (isPlanningChunk(data)) {
                  if (data.type === 'planning_start') setIndicator(`Planning (${subAgentDisplayName})...`, 'thinking_start');
                  else if (data.type === 'planning_end') setIndicator(`Executing ${subAgentDisplayName}...`, 'sub_agent_icon');
              }
          }
      } else { 
          console.log(`[DEBUG ROUTING] Routing ${data.type} chunk from ${agentName} to main handler`);
          switch (data.type) {
              case 'stream_start':
                  targetMessage.timestamp = data.timestamp ? new Date(data.timestamp).getTime() : Date.now();
                  DEBUG && console.log(`[API Stream] ${data.type} chunk processed, message timestamp set to: ${targetMessage.timestamp}`);
                  break;
              case 'stream_end':
                  // Finalize tool_call_block events from targetMessage.toolResponses
                  refreshToolCallBlock(targetMessage, subAgentTimelines);
                  // Sort all displayable events by timestamp finally
                  targetMessage.displayableEvents?.sort((a, b) => a.timestamp - b.timestamp);
                  DEBUG && console.log(`[API Stream] ${data.type} chunk processed, displayableEvents finalized and sorted.`);
                  // Freeze the status line for this message (no icon/shimmer)
                  freezeStatusLine();
                  break;

              case 'content':
                  const contentChunk = data as ContentChunk;
                  
                  // Check if this content chunk belongs to a tool (has tool_call_id)
                  if (contentChunk.tool_call_id) {
                      DEBUG && console.log(`[DEBUG ROUTING] Content chunk with tool_call_id ${contentChunk.tool_call_id} - routing to updateSubAgentContent`);
                      updateSubAgentContent(targetMessage, data);
                  } else if (contentChunk.role === 'assistant' && agentName === PRIMARY_AGENT_NAME) {
                      if (contentChunk.content) { // Ensure content is not empty or null
                          targetMessage.displayableEvents!.push({
                              id: `cs-${contentChunk.chunk_id || Date.now()}`,
                              type: 'content_segment',
                              timestamp: new Date(contentChunk.timestamp!).getTime(), // Assert timestamp exists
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
                      DEBUG && console.log(`[API Stream] Skipping content chunk: role=${contentChunk.role}, agent=${agentName}`);
                  }
                  break;

              case 'tool_start':
                  const tsChunk = data as ToolStartChunk;
                  // Use addToolCallPlaceholder to ensure toolResponses array is populated
                  addToolCallPlaceholder(targetMessage, tsChunk); 
                  // Enhance the entry in toolResponses (if needed) or rely on addToolCallPlaceholder to set all fields
                  const existingToolResponse = targetMessage.toolResponses?.find(tr => tr.tool_call_id === tsChunk.tool_call_id);
                  if (existingToolResponse) {
                      existingToolResponse.tool_request_batch_id = tsChunk.tool_request_batch_id; // Add batch_id
                      existingToolResponse.timestamp_start = tsChunk.timestamp ? new Date(tsChunk.timestamp).getTime() : Date.now();
                      if (tsChunk.execution_level !== 'sub_agent') activePrimaryToolCalls.add(tsChunk.tool_call_id);
                  } 
                  // Ensure tool block appears/updates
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
                  // Tool progress chunks are handled by the routing logic above
                  // They get routed to updateSubAgentContent since they have tool_call_id
                  DEBUG && console.log(`[API Stream] Tool progress chunk processed for tool_call_id: ${(data as any).tool_call_id}`);
                  break;
            
              case 'planning_result':
                  const planResultChunk = data as PlanningResultChunk;
                  // Find and update existing planning_summary event created by planning_start
                  const existingPlanEvent = targetMessage.displayableEvents!.find(
                      event => event.type === 'planning_summary' && event.id.includes(planResultChunk.call_id)
                  );
                  if (existingPlanEvent) {
                      // Update existing event with final data (keep original start timestamp)
                      existingPlanEvent.data = planResultChunk.result as PlanResult;
                  } else {
                      // Fallback: create new event if somehow missing (shouldn't happen normally)
                      targetMessage.displayableEvents!.push({
                          id: `plan-${planResultChunk.call_id}-${planResultChunk.timestamp}`,
                          type: 'planning_summary',
                          timestamp: new Date(planResultChunk.timestamp!).getTime(),
                          data: planResultChunk.result as PlanResult
                      });
                  }
                  // ... existing plannerState and indicator logic for master agent ...
                  if (targetMessage.planDetails) { // Keep legacy fields for now if used elsewhere
                      targetMessage.planDetails.result = planResultChunk.result;
                      targetMessage.planDetails.status = 'completed';
                  }
                  break;

              case 'thinking_result':
                  const thinkResultChunk = data as ThinkingResultChunk;
                  // Find and update existing thinking_summary event created by thinking_start
                  const existingThinkEvent = targetMessage.displayableEvents!.find(
                      event => event.type === 'thinking_summary' && event.id.includes(thinkResultChunk.call_id)
                  );
                  if (existingThinkEvent) {
                      // Update existing event with final data (keep original start timestamp)
                      existingThinkEvent.data = thinkResultChunk.result as ThinkingResult;
                  } else {
                      // Fallback: create new event if somehow missing (shouldn't happen normally)
                      targetMessage.displayableEvents!.push({
                          id: `think-${thinkResultChunk.call_id}-${thinkResultChunk.timestamp}`,
                          type: 'thinking_summary',
                          timestamp: new Date(thinkResultChunk.timestamp!).getTime(),
                          data: thinkResultChunk.result as ThinkingResult
                      });
                  }
                  // ... existing thinkingState and indicator logic for master agent ...
                   if (targetMessage.thinkingDetails) { // Keep legacy fields for now
                      targetMessage.thinkingDetails.result = thinkResultChunk.result;
                      targetMessage.thinkingDetails.status = 'completed';
                  }
                  break;

              case 'reflection_start':
                  ensureReflectionDetails(targetMessage);
                  const reflectStartChunk = data as ReflectionStartChunk;
                  const reflectionStartTs = reflectStartChunk.timestamp ? new Date(reflectStartChunk.timestamp).getTime() : Date.now();
                  
                  // Create DisplayableTimelineEvent immediately with start timestamp
                  targetMessage.displayableEvents!.push({
                      id: `reflect-${reflectStartChunk.call_id}-${reflectStartChunk.timestamp}`,
                      type: 'reflection_summary',
                      timestamp: reflectionStartTs,
                      data: { is_adequate: false, critique: null, refined_response: null } // Placeholder data structure
                  });
                  
                  // Keep legacy reflectionDetails for backward compatibility
                  if (targetMessage.reflectionDetails) {
                      targetMessage.reflectionDetails.status = 'pending';
                      targetMessage.reflectionDetails.critiqueText = '';
                      targetMessage.reflectionDetails.refinementText = '';
                      targetMessage.reflectionDetails.error = null;
                      targetMessage.reflectionDetails.timestamp = reflectionStartTs;
                  }
                  // Store start timestamp and call_id for later use in reflection_result
                  (reflectionState as any).startTimestamp = reflectionStartTs;
                  (reflectionState as any).callId = reflectStartChunk.call_id;
                  setIndicator('Reflecting...', data.type);
                  reflectionState.isReflecting = true;
                  reflectionState.accumulatedCritiqueText = "";
                  reflectionState.accumulatedRefinementText = "";
                  reflectionState.error = null;
                  break;

              case 'reflection_critique_data':
                  const critDataChunk = data as ReflectionCritiqueDataChunk;
                  if (reflectionState.isReflecting) { reflectionState.accumulatedCritiqueText += critDataChunk.content || ""; }
                  if (targetMessage.reflectionDetails) { targetMessage.reflectionDetails.critiqueText = reflectionState.accumulatedCritiqueText; }
                  break;
              case 'reflection_refinement_data':
                  const refineDataChunk = data as ReflectionRefinementDataChunk;
                  if (reflectionState.isReflecting) { reflectionState.accumulatedRefinementText += refineDataChunk.content || ""; }
                  if (targetMessage.reflectionDetails) { targetMessage.reflectionDetails.refinementText = reflectionState.accumulatedRefinementText; }
                  break;
              case 'reflection_end':
                  if (targetMessage.reflectionDetails) { targetMessage.reflectionDetails.status = reflectionState.error ? 'error' : 'completed'; if(reflectionState.error) targetMessage.reflectionDetails.error = { message: reflectionState.error }; }
                  reflectionState.isReflecting = false; /* ... existing indicator logic ... */ break;
              
              case 'reflection_result':
                  const reflectResultChunk = data as ReflectionResultChunk;
                  // Find and update existing reflection_summary event created by reflection_start
                  const existingReflectEvent = targetMessage.displayableEvents!.find(
                      event => event.type === 'reflection_summary' && event.id.includes(reflectResultChunk.call_id)
                  );
                  if (existingReflectEvent) {
                      // Update existing event with final data (keep original start timestamp)
                      existingReflectEvent.data = reflectResultChunk.result as ReflectionResult;
                  } else {
                      // Fallback: create new event if somehow missing (shouldn't happen normally)
                      targetMessage.displayableEvents!.push({
                          id: `reflect-${reflectResultChunk.call_id}-${reflectResultChunk.timestamp}`,
                          type: 'reflection_summary',
                          timestamp: reflectResultChunk.timestamp ? new Date(reflectResultChunk.timestamp).getTime() : Date.now(),
                          data: reflectResultChunk.result as ReflectionResult
                      });
                  }
                   // ... existing reflectionState and indicator logic for master agent ...
                  if (targetMessage.reflectionDetails) { // Keep legacy fields for now
                      targetMessage.reflectionDetails.result = reflectResultChunk.result;
                      targetMessage.reflectionDetails.status = 'completed';
                  }
                  break;

              // Cases for *_start and *_data for cognitive phases for Master Agent:
              // Create DisplayableTimelineEvent immediately on *_start (for responsive UX), update on *_result
              case 'planning_start':
                  DEBUG && console.log("[API Stream] Primary agent planning_start");
                  const planStartChunk = data as PlanningStartChunk;
                  const planStartTs = planStartChunk.timestamp ? new Date(planStartChunk.timestamp).getTime() : Date.now();
                  
                  // Create DisplayableTimelineEvent immediately with start timestamp
                  targetMessage.displayableEvents!.push({
                      id: `plan-${planStartChunk.call_id}-${planStartChunk.timestamp}`,
                      type: 'planning_summary',
                      timestamp: planStartTs,
                      data: { requires_plan: true, thoughts: '', plan_steps: [] } // Placeholder data structure
                  });
                  
                  // Keep legacy planDetails for backward compatibility
                  if (!targetMessage.planDetails) { targetMessage.planDetails = { text: '', isExpanded: false, status: 'pending', timestamp: planStartTs }; }
                  else { targetMessage.planDetails.status = 'pending'; targetMessage.planDetails.text = ''; targetMessage.planDetails.error = null; targetMessage.planDetails.timestamp = planStartTs;}
                  setIndicator('Planning...', data.type);
                  plannerState.isPlanning = true; plannerState.accumulatedPlanText = ""; plannerState.error = null;
                  break;
              case 'planning_data':
                  const planDataChunk = data as PlanningDataChunk;
                  if (plannerState.isPlanning) { plannerState.accumulatedPlanText += planDataChunk.content || ""; }
                  if (targetMessage.planDetails) { targetMessage.planDetails.text = plannerState.accumulatedPlanText; }
                  break;
              case 'planning_end':
                  if (targetMessage.planDetails) { targetMessage.planDetails.status = plannerState.error ? 'error' : 'completed'; if(plannerState.error) targetMessage.planDetails.error = plannerState.error; }
                  plannerState.isPlanning = false; /* ... existing indicator logic ... */ break;
              case 'thinking_start':
                  const thinkStartChunk = data as ThinkingStartChunk;
                  const thinkStartTs = thinkStartChunk.timestamp ? new Date(thinkStartChunk.timestamp).getTime() : Date.now();
                  
                  // Create DisplayableTimelineEvent immediately with start timestamp
                  targetMessage.displayableEvents!.push({
                      id: `think-${thinkStartChunk.call_id}-${thinkStartChunk.timestamp}`,
                      type: 'thinking_summary',
                      timestamp: thinkStartTs,
                      data: { thoughts: '' } // Placeholder data structure
                  });
                  
                  // Keep legacy thinkingDetails for backward compatibility
                  if (!targetMessage.thinkingDetails) { targetMessage.thinkingDetails = { text: '', isExpanded: false, status: 'pending', timestamp: thinkStartTs }; }
                  else { targetMessage.thinkingDetails.status = 'pending'; targetMessage.thinkingDetails.text = ''; targetMessage.thinkingDetails.error = null; targetMessage.thinkingDetails.timestamp = thinkStartTs; }
                  setIndicator('Thinking...', data.type); 
                  thinkingState.isActive = true; thinkingState.accumulatedText = ""; thinkingState.error = null;
                  break;
              case 'thinking_data':
                  const thinkDataChunk = data as ThinkingDataChunk;
                  if (thinkingState.isActive) { thinkingState.accumulatedText += thinkDataChunk.content || ""; }
                  if (targetMessage.thinkingDetails) { targetMessage.thinkingDetails.text = thinkingState.accumulatedText; }
                  break;
              case 'thinking_end':
                  if (targetMessage.thinkingDetails) { targetMessage.thinkingDetails.status = thinkingState.error ? 'error' : 'completed'; if(thinkingState.error) targetMessage.thinkingDetails.error = { message: thinkingState.error }; }
                  thinkingState.isActive = false; /* ... existing indicator logic ... */ break;
              case 'error':
                  const errorInfo = getErrorInfo(data);
                  if (errorInfo) {
                      DEBUG && console.log(`[API Stream] Error: ${errorInfo.message}`);
                      
                      // Handle planning errors
                      if (plannerState.isPlanning) {
                          plannerState.error = { message: errorInfo.message, type: errorInfo.type };
                          if (targetMessage.planDetails) {
                              targetMessage.planDetails.status = 'error';
                              targetMessage.planDetails.error = { message: errorInfo.message, type: errorInfo.type };
                          }
                          plannerState.isPlanning = false;
                      }
                      
                      // Handle thinking errors
                      if (thinkingState.isActive) {
                          thinkingState.error = errorInfo.message;
                          if (targetMessage.planDetails) {
                              targetMessage.planDetails.status = 'error';
                              targetMessage.planDetails.error = { message: errorInfo.message, type: errorInfo.type };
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
                  DEBUG && console.log(`[API Stream] Status (${statusChunk.level}): ${statusChunk.content}`);
                  break;

              case 'system':
                  // Handle system chunks
                  DEBUG && console.log(`[API Stream] System chunk processed`);
                  break;

              default:
                  DEBUG && console.log(`[API Stream] Unhandled chunk type for master agent displayableEvents: ${data.type}`);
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
                                      DEBUG && console.log(`[API Stream] Persisted subAgentTimelines for message ${assistantMessageReactive.id}`, assistantMessageReactive.subAgentTimelines);
                                  } catch (cloneError) {
                                      console.error("[API Stream] Error cloning subAgentTimelines for persistence:", cloneError);
                                      // Fallback: store a reference, though this is not ideal for historical state
                                      // assistantMessageReactive.subAgentTimelines = subAgentTimelines; 
                                  }
                              }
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
                  if (!hasFinalContentStarted.value && indicatorState.name !== null && activePrimaryToolCalls.size === 0) { // If a tool was active but no content came after
                      setIndicator(null, null); 
                  }
              } else { // Non-streaming response
                  console.log('[DEBUG] Entering non-streaming branch');
                  const data: AgentResponse = await response.json();
                  DEBUG && console.log('[DEBUG] Non-streaming response data:', data);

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
