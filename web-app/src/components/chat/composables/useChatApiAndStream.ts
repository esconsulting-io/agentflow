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
// *** Import SparklesIcon ***
import { SparklesIcon } from '@heroicons/vue/24/outline'; // Or solid
// *** Import CalculatorIcon, CloudIcon, RectangleGroupIcon, BeakerIcon, CpuChipIcon ***
import { CalculatorIcon, CloudIcon, RectangleGroupIcon, BeakerIcon, CpuChipIcon } from '@heroicons/vue/24/solid'; // Keep relevant icons
// *** Import CommandLineIcon ***
import { CommandLineIcon } from '@heroicons/vue/24/outline'; // Keep relevant icons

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

// *** Helper to get icon component reference ***
// (Moved this logic here as setIndicator needs it)
const getIconComponent = (iconName: string | null | undefined) => {
    switch (iconName?.toLowerCase()) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return CpuChipIcon; // Better icon for sub-agent delegation
        case 'salesforceagent': return CloudIcon; // Add SalesforceAgent case
        case 'run_soql_query': return CommandLineIcon; // Salesforce SOQL query tool
        case 'thinking': return SparklesIcon;
        case 'thinking_start': return SparklesIcon;
        case 'planning_start': return SparklesIcon;
        case 'reflection_start': return SparklesIcon;
        case 'tool_start': return BeakerIcon;
        case 'tool_end': return BeakerIcon;
        // Add specific handling for known sub-agents
        case 'masteragent': return CpuChipIcon;
        default: 
            // For sub-agents, use CpuChipIcon; for unknown tools, use BeakerIcon
            if (iconName && (iconName.toLowerCase().includes('agent') || iconName.toLowerCase().includes('subagent'))) {
                return CpuChipIcon; // CPU chip represents AI agent processing
            }
            return BeakerIcon; // Default for unknown tools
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
    
    // Use the new chunk utils for consistent agent name extraction
    const { getAgentName } = useChunkUtils();
    
    // Filter top-level responses for the primary agent
    const topLevelResponses = toolResponses.filter(
      tr => !tr.parent_tool_call_id && tr.execution_context?.agent_name === PRIMARY_AGENT_NAME
    );

    if (topLevelResponses.length === 0) return [];

    const groups: GroupedToolResponse[] = [];
    let currentToolGroup: GroupedToolResponse | null = null;

    // Grouping logic (copied/adapted from useToolStateAndLogic)
    for (const response of topLevelResponses) {
      const isSubAgent = response.execution_context?.execution_level === 'sub_agent';
      const isTool = response.execution_context?.execution_level === 'standard_tool';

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
           status: (response.status === 'pending' || response.status === undefined) ? 'processing' : response.status,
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
        if (group.calls.length === 0) {
          group.status = 'completed'; 
        } else {
          // Map 'pending' or undefined call statuses to 'processing' for the purpose of the Set
          const statuses = new Set(group.calls.map(call => {
            const currentStatus = call.status;
            if (currentStatus === 'pending' || currentStatus === undefined) {
              return 'processing'; 
            }
            return currentStatus; // Now only 'processing', 'completed', or 'error'
          }));

          if (statuses.has('error')) {
            // Check original call statuses for 'mixed' determination to include pending
            const hasNonErrorProgress = group.calls.some(call => {
                const s = call.status; // Use original status here
                return s !== 'error' && (s === 'completed' || s === 'processing' || s === 'pending');
            });
            group.status = hasNonErrorProgress ? 'mixed' : 'error';
          } else if (statuses.has('processing')) { // If any are processing (this now includes those that were pending)
            if (statuses.has('completed')) { // And some are completed
              group.status = 'mixed';
            } else { // Only processing (no completed, no error)
              group.status = 'processing';
            }
          } else if (statuses.has('completed')) { // Only completed (no error, no processing)
            group.status = 'completed';
          } else { // Should ideally not be reached if map always returns a valid status
            group.status = 'processing'; // Default fallback
          }
        }

        if (group.calls.length > 0) {
          group.icon = group.calls[0].icon || null;
        }

      } else if (group.type === 'sub_agent') {
        const subAgentCallStatus = group.subAgentCall?.status;
        if (subAgentCallStatus === 'completed') {
          group.status = 'completed';
        } else if (subAgentCallStatus === 'error') {
          group.status = 'error';
        } else { // 'pending', 'processing', or undefined for the sub-agent tool call itself
          group.status = 'processing';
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
  subAgentTimelines,
  addToolCallPlaceholder,
  updateToolResponse,
  updateSubAgentContent,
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
  const MIN_THINKING_DISPLAY_DURATION = 500; // Show thinking for at least 500ms (was 5000ms for testing)
  const initialThinkingDisplayUntil = ref<number | null>(null); // ADDED: To enforce initial "Thinking..." display

  // --- Refined Indicator Logic --- ADAPTED to use indicatorState
  const setIndicator = (activityName: string | null, icon: string | null = null) => {
    const now = Date.now();

    // If we are trying to set a new non-Thinking status while initial Thinking should be enforced
    if (initialThinkingDisplayUntil.value && 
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

    if (isStartingInitialThinking && !initialThinkingDisplayUntil.value) { // Only set override if not already in an override period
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
    if (thinkingIndicatorStartTime.value) {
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
      console.log('[DEBUG TIMING] → No thinking indicator start time tracked');
    }
    
    // Clear immediately if minimum time has passed or no thinking indicator was active
    console.log('[DEBUG TIMING] → Clearing indicator immediately');
    setIndicator(null);
  };

  // --- Stream Processing Logic ---
  const handleStreamChunk = (data: StreamChunk, targetMessage: Message) => {
      // --- Enhanced routing logic (STEP 1) ---
      const executionLevel = data.execution_level || 'master_agent';
      const agentName = data.agent_name || 'Unknown';
      const parentCallId = data.parent_call_id;
      
      // Route to sub-agent content update based on agent name or parent call ID
      // The backend sends SalesforceAgent chunks with execution_level="master_agent" but agent_name="SalesforceAgent"
      // So we need to route by agent name instead of execution level or parent call ID
      // Also route nested tool calls (tool_start/tool_end) that have a parent_call_id to sub-agent timelines
      const routeToUpdateSubAgentContent = 
        agentName !== PRIMARY_AGENT_NAME && agentName !== 'Unknown' ||
        (data.type === 'tool_start' || data.type === 'tool_end') && parentCallId;

      DEBUG && console.log(`[API Stream] Chunk type: ${data.type}, ExecutionLevel: ${executionLevel}, Agent: ${agentName}, ParentCallId: ${parentCallId}, routeToUpdateSubAgentContent: ${routeToUpdateSubAgentContent}`);

      if (routeToUpdateSubAgentContent) {
          // Route all sub-agent chunks to sub-agent content handler
          console.log(`[DEBUG ROUTING] Routing ${data.type} chunk from ${agentName} to updateSubAgentContent`);
          updateSubAgentContent(targetMessage, data);
          // Indicator logic for sub-agent's internal phases
          if (data.agent_name && data.agent_name !== PRIMARY_AGENT_NAME) {
              const subAgentDisplayName = getAgentDisplayName(data);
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
              case 'stream_end':
                  // Handle stream lifecycle chunks
                  DEBUG && console.log(`[API Stream] ${data.type} chunk processed`);
                  break;

              case 'content':
                  const contentChunk = data as ContentChunk;
                  DEBUG && console.log(`[API Stream] Content chunk received. ExecutionLevel: ${executionLevel}, Agent: ${agentName}, Role: ${contentChunk.role}, plannerState.isPlanning: ${plannerState.isPlanning}, thinkingState.isActive: ${thinkingState.isActive}, content: "${contentChunk.content}"`);
                  
                  // IMPORTANT: Only process content chunks with role "assistant" as agent content
                  // Tool content (role: "tool") should not be mixed with agent content
                  if (contentChunk.role !== 'assistant') {
                      DEBUG && console.log(`[API Stream] Skipping content chunk with role "${contentChunk.role}" - not agent content`);
                      break;
                  }
                  
                  // Only add content to master agent if it's explicitly from the master agent
                  if (agentName === PRIMARY_AGENT_NAME) {
                      // Filter out obvious tool result duplications
                      const content = contentChunk.content || '';
                      const looksLikeToolResult = content.startsWith('{') && 
                                                 (content.includes('"location"') || 
                                                  content.includes('"temperature"') || 
                                                  content.includes('"result"') ||
                                                  content.includes('"records"') ||
                                                  content.includes('"totalSize"') ||
                                                  content.includes('"attributes"') ||
                                                  content.includes('"timestamp"')) &&
                                                 content.includes('}');
                      
                      if (looksLikeToolResult && targetMessage.toolResponses && targetMessage.toolResponses.length > 0) {
                          // Check if this content is very similar to a recent tool result
                          const recentToolResult = targetMessage.toolResponses[targetMessage.toolResponses.length - 1];
                          const toolResultStr = typeof recentToolResult.result === 'string' ? 
                                               recentToolResult.result : 
                                               JSON.stringify(recentToolResult.result);
                          
                          // Compare content similarity (simple check for now)
                          const contentSimilarity = content.length > 50 && toolResultStr.length > 50 && 
                                                   (content.includes(toolResultStr.substring(10, 50)) || 
                                                    toolResultStr.includes(content.substring(10, 50)));
                          
                          if (contentSimilarity) {
                              DEBUG && console.log(`[API Stream] Skipping potential tool result duplication: "${content.substring(0, 100)}"`);
                          } else {
                              // Different content, add it
                              targetMessage.content += content;
                              hasFinalContentStarted.value = true;
                              DEBUG && console.log(`[API Stream] Added content to message. Total content length: ${targetMessage.content.length}`);
                          }
                      } else {
                          // Always add content for master agent, regardless of planning/thinking state
                          // The final content usually comes after planning/thinking ends
                          
                          // Simple deduplication: don't add if this content would create an immediate repetition
                          const currentContent = targetMessage.content;
                          const newContent = content;
                          
                          // Check if the new content would create an immediate duplication
                          if (newContent.length > 50 && currentContent.length > 50) {
                              const trimmedCurrent = currentContent.trim();
                              const trimmedNew = newContent.trim();
                              
                              // Check if the new content is exactly the same as the end of current content
                              if (trimmedCurrent.endsWith(trimmedNew)) {
                                  DEBUG && console.log(`[API Stream] Skipping duplicate content: "${newContent.substring(0, 100)}..."`);
                                  break; // Skip adding this duplicate content
                              }
                          }
                          
                          targetMessage.content += content;
                          hasFinalContentStarted.value = true;
                          
                          DEBUG && console.log(`[API Stream] Added content to message. Total content length: ${targetMessage.content.length}`);
                      }
                      
                      // Clear indicator when content starts flowing and no primary tasks are active
                      // Use timing logic to ensure thinking indicator stays visible long enough
                      if (activePrimaryToolCalls.size === 0) {
                          clearIndicatorWithTiming();
                      }
                      
                  } else {
                      DEBUG && console.warn(`[API Stream] Content chunk from ${agentName} not routed to sub-agent but also not for master agent - investigate routing`);
                  }
                  break;

              case 'tool_start':
                  const tsChunk = data as ToolStartChunk;
                  addToolCallPlaceholder(targetMessage, tsChunk);
                  if (tsChunk.tool_call_id && tsChunk.execution_level !== 'sub_agent') activePrimaryToolCalls.add(tsChunk.tool_call_id);
                  
                  // Determine proper indicator name based on execution level and tool name
                  let indicatorName = 'Running Tool...';
                  let indicatorIcon = 'tool_start';
                  
                  if (tsChunk.execution_level === 'sub_agent' && tsChunk.tool_name) {
                      // For sub-agent calls, use a more specific and friendly name
                      if (tsChunk.tool_name === 'SalesforceAgent') {
                          indicatorName = 'Consulting Salesforce Expert...';
                          indicatorIcon = 'salesforceagent'; // This will map to CloudIcon
                      } else {
                          indicatorName = `Consulting ${tsChunk.tool_name}...`;
                          indicatorIcon = tsChunk.tool_name.toLowerCase();
                      }
                  } else if (tsChunk.tool_name) {
                      // For regular tools
                      if (tsChunk.tool_name === 'run_soql_query') {
                          indicatorName = 'Running Salesforce Query...';
                      } else {
                          indicatorName = `Running ${tsChunk.tool_name}...`;
                      }
                      indicatorIcon = tsChunk.icon || tsChunk.tool_name.toLowerCase() || 'tool_start';
                  }
                  
                  // Update indicator immediately (smooth transition)
                  setIndicator(indicatorName, indicatorIcon);
                  
                  // For sub-agent calls, immediately show "Thinking..." to give instant feedback
                  if (tsChunk.execution_level === 'sub_agent') {
                      // Set a short timeout to transition to "Thinking..." 
                      setTimeout(() => {
                          if (tsChunk.tool_name === 'SalesforceAgent') {
                              setIndicator('Thinking...', 'thinking');
                          } else {
                              setIndicator('Thinking...', 'thinking');
                          }
                      }, 100); // Very short delay to show initial delegation message first
                  }
                  
                  // Recompute grouped responses to show the new tool immediately
                  targetMessage.groupedToolResponses = computeGroupedTools(
                      targetMessage.toolResponses,
                      subAgentTimelines
                  );
                  break;

              case 'tool_end':
                  const teChunk = data as ToolEndChunk;
                  updateToolResponse(targetMessage, teChunk);
                  if (teChunk.tool_call_id) activePrimaryToolCalls.delete(teChunk.tool_call_id);
                  
                  // Recompute grouped responses to show the updated tool result
                  targetMessage.groupedToolResponses = computeGroupedTools(
                      targetMessage.toolResponses,
                      subAgentTimelines
                  );
                  
                  // Smooth transition logic after tool completion
                  if (activePrimaryToolCalls.size > 0) {
                      // Still have active tools - show the next one
                      setIndicator('Running Additional Tools...', 'tool_start');
                  } else {
                      // No more active tools
                      if (hasFinalContentStarted.value) {
                          // Final content has started, clear indicator
                          setIndicator(null);
                      } else {
                          // Check if we should show thinking for the master agent
                          if (thinkingState.isActive) {
                              setIndicator('Thinking...', 'thinking');
                          } else {
                              // Clear indicator if no thinking is happening
                              setIndicator(null);
                          }
                      }
                  }
                  break;
            
              // Only process master agent thinking/planning/reflection here
              // Sub-agent phases are handled by updateSubAgentContent above
              case 'planning_start':
                  DEBUG && console.log("[API Stream] Primary agent planning_start");
                  if (!targetMessage.planDetails) {
                      targetMessage.planDetails = { 
                          text: '', 
                          isExpanded: false, 
                          status: 'pending', 
                          error: null,
                          timestamp: Date.now() // Add timestamp for chronological ordering
                      };
                  }
                  targetMessage.planDetails.status = 'pending';
                  targetMessage.planDetails.text = "";
                  targetMessage.planDetails.error = null;
                  if (!targetMessage.planDetails.timestamp) {
                      targetMessage.planDetails.timestamp = Date.now();
                  }
                  setIndicator('Planning...', data.type);
                  plannerState.isPlanning = true;
                  plannerState.accumulatedPlanText = "";
                  plannerState.error = null;
                  break;

              case 'planning_data':
                  DEBUG && console.log("[API Stream] Primary agent planning_data");
                  console.log(`[DEBUG PLANNING] planning_data chunk:`, {
                    type: data.type,
                    agent_name: data.agent_name,
                    execution_level: data.execution_level,
                    content: data.content,
                    content_length: data.content?.length,
                    plannerState_isPlanning: plannerState.isPlanning
                  });
                  const planDataChunk = data as PlanningDataChunk;
                  if (plannerState.isPlanning) {
                      console.log(`[DEBUG PLANNING] Adding to plannerState.accumulatedPlanText: "${planDataChunk.content}"`);
                      plannerState.accumulatedPlanText += planDataChunk.content || "";
                      if (targetMessage.planDetails) {
                          targetMessage.planDetails.text = plannerState.accumulatedPlanText;
                      }
                  } else {
                      console.log(`[DEBUG PLANNING] NOT adding because plannerState.isPlanning is false`);
                  }
                  break;

              case 'planning_result':
                  DEBUG && console.log("[API Stream] Primary agent planning_result");
                  const planResultChunk = data as PlanningResultChunk;
                  if (targetMessage.planDetails) {
                      targetMessage.planDetails.result = planResultChunk.result;
                  }
                  break;

              case 'planning_end':
                  DEBUG && console.log("[API Stream] Primary agent planning_end");
                  if (targetMessage.planDetails) {
                      targetMessage.planDetails.text = plannerState.accumulatedPlanText;
                      targetMessage.planDetails.status = plannerState.error ? 'error' : 'completed';
                      if (plannerState.error) {
                          targetMessage.planDetails.error = plannerState.error;
                      }
                  }
                  plannerState.isPlanning = false;
                  
                  // Clear indicator if no other primary tasks are active
                  if (activePrimaryToolCalls.size === 0 && !thinkingState.isActive) {
                      if (hasFinalContentStarted.value) {
                          setIndicator(null);
                      } else {
                          setIndicator('Thinking...', 'thinking_start');
                      }
                  }
                  break;

              case 'thinking_start':
                  DEBUG && console.log("[API Stream] Primary agent thinking_start");
                  if (!targetMessage.thinkingDetails) {
                      targetMessage.thinkingDetails = { 
                          text: '', 
                          isExpanded: false, 
                          status: 'pending', 
                          error: null,
                          timestamp: Date.now() // Add timestamp for chronological ordering
                      };
                  }
                  targetMessage.thinkingDetails.status = 'pending';
                  targetMessage.thinkingDetails.text = "";
                  targetMessage.thinkingDetails.error = null;
                  if (!targetMessage.thinkingDetails.timestamp) {
                      targetMessage.thinkingDetails.timestamp = Date.now();
                  }
                  setIndicator('Thinking...', data.type);
                  thinkingState.isActive = true;
                  thinkingState.accumulatedText = "";
                  thinkingState.error = null;
                  break;

              case 'thinking_data':
                  DEBUG && console.log("[API Stream] Primary agent thinking_data");
                  const thinkDataChunk = data as ThinkingDataChunk;
                  if (thinkingState.isActive) {
                      thinkingState.accumulatedText += thinkDataChunk.content || "";
                      if (targetMessage.thinkingDetails) {
                          targetMessage.thinkingDetails.text = thinkingState.accumulatedText;
                      }
                  }
                  break;

              case 'thinking_result':
                  DEBUG && console.log("[API Stream] Primary agent thinking_result");
                  const thinkResultChunk = data as ThinkingResultChunk;
                  if (targetMessage.thinkingDetails) {
                      targetMessage.thinkingDetails.result = thinkResultChunk.result;
                  }
                  break;

              case 'thinking_end':
                  DEBUG && console.log("[API Stream] Primary agent thinking_end");
                  if (targetMessage.thinkingDetails) {
                      targetMessage.thinkingDetails.text = thinkingState.accumulatedText;
                      targetMessage.thinkingDetails.status = thinkingState.error ? 'error' : 'completed';
                      if (thinkingState.error) {
                          targetMessage.thinkingDetails.error = { message: thinkingState.error };
                      }
                  }
                  thinkingState.isActive = false;
                  
                  // Clear indicator if no other primary tasks are active
                  if (activePrimaryToolCalls.size === 0 && !plannerState.isPlanning) {
                      if (hasFinalContentStarted.value) {
                          setIndicator(null);
                      } else {
                          setIndicator('Thinking...', 'thinking_start');
                      }
                  }
                  break;

              case 'reflection_start':
                  DEBUG && console.log("[API Stream] Primary agent reflection_start");
                  ensureReflectionDetails(targetMessage);
                  if (targetMessage.reflectionDetails) {
                      targetMessage.reflectionDetails.status = 'pending';
                      targetMessage.reflectionDetails.critiqueText = '';
                      targetMessage.reflectionDetails.refinementText = '';
                      targetMessage.reflectionDetails.error = null;
                      if (!targetMessage.reflectionDetails.timestamp) {
                          targetMessage.reflectionDetails.timestamp = Date.now(); // Add timestamp for chronological ordering
                      }
                  }
                  setIndicator('Reflecting...', data.type);
                  reflectionState.isReflecting = true;
                  reflectionState.accumulatedCritiqueText = "";
                  reflectionState.accumulatedRefinementText = "";
                  reflectionState.error = null;
                  break;

              case 'reflection_critique_data':
                  DEBUG && console.log("[API Stream] Primary agent reflection_critique_data");
                  const critDataChunk = data as ReflectionCritiqueDataChunk;
                  if (reflectionState.isReflecting) {
                      reflectionState.accumulatedCritiqueText += critDataChunk.content || "";
                      ensureReflectionDetails(targetMessage);
                      if (targetMessage.reflectionDetails) {
                          targetMessage.reflectionDetails.critiqueText = reflectionState.accumulatedCritiqueText;
                      }
                  }
                  break;

              case 'reflection_refinement_data':
                  DEBUG && console.log("[API Stream] Primary agent reflection_refinement_data");
                  const refineDataChunk = data as ReflectionRefinementDataChunk;
                  if (reflectionState.isReflecting) {
                      reflectionState.accumulatedRefinementText += refineDataChunk.content || "";
                      ensureReflectionDetails(targetMessage);
                      if (targetMessage.reflectionDetails) {
                          targetMessage.reflectionDetails.refinementText = reflectionState.accumulatedRefinementText;
                      }
                  }
                  break;

              case 'reflection_result':
                  DEBUG && console.log("[API Stream] Primary agent reflection_result");
                  const reflectResultChunk = data as ReflectionResultChunk;
                  ensureReflectionDetails(targetMessage);
                  if (targetMessage.reflectionDetails) {
                      targetMessage.reflectionDetails.result = reflectResultChunk.result;
                  }
                  break;

              case 'reflection_end':
                  DEBUG && console.log("[API Stream] Primary agent reflection_end");
                  ensureReflectionDetails(targetMessage);
                  if (targetMessage.reflectionDetails) {
                      targetMessage.reflectionDetails.critiqueText = reflectionState.accumulatedCritiqueText;
                      targetMessage.reflectionDetails.refinementText = reflectionState.accumulatedRefinementText;
                      targetMessage.reflectionDetails.status = reflectionState.error ? 'error' : 'completed';
                      if (reflectionState.error) {
                          targetMessage.reflectionDetails.error = { message: reflectionState.error };
                      }
                  }
                  reflectionState.isReflecting = false;
                  
                  // Clear indicator
                  if (activePrimaryToolCalls.size === 0 && !plannerState.isPlanning && !thinkingState.isActive) {
                      setIndicator(null);
                  }
                  break;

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
                  DEBUG && console.log(`[API Stream] Unhandled chunk type: ${data.type}`);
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

              const response = await fetch('/api/agent', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify(payloadForBackend),
                  signal: AbortSignal.timeout(120000)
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
                              assistantMessageReactive.groupedToolResponses = computeGroupedTools(
                                  assistantMessageReactive.toolResponses,
                                  subAgentTimelines // Pass reactive state directly for computation
                              );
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
                  console.log('[DEBUG] Non-streaming response data:', data);
                  const toolResponses = data.tool_results?.map(tr => ({ ...tr, id: tr.call_id || generateMsgId(), status: tr.error ? 'error' : 'completed' } as DisplayToolResponse)) || [];
                  const grouped = computeGroupedTools(toolResponses, subAgentTimelines);
                  
                  Object.assign(assistantMessageReactive, { // Update reactive message
                      content: data.content,
                      toolResponses: toolResponses,
                      groupedToolResponses: grouped,
                      // planDetails: data.planDetails // If non-streaming includes plan details
                  });

                  // PERSIST subAgentTimelines to the message for non-streaming
                  if (Object.keys(subAgentTimelines).length > 0) {
                      try {
                          assistantMessageReactive.subAgentTimelines = JSON.parse(JSON.stringify(subAgentTimelines));
                          DEBUG && console.log(`[API Stream] Persisted subAgentTimelines for non-streaming message ${assistantMessageReactive.id}`, assistantMessageReactive.subAgentTimelines);
                      } catch (cloneError) {
                          console.error("[API Stream] Error cloning subAgentTimelines for non-streaming persistence:", cloneError);
                      }
                  }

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
          console.log('Final check: Clearing indicator as all activities seem complete from useChatApiAndStream.');
          setIndicator(null);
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
    }
  };
}
