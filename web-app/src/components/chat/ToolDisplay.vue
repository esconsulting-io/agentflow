<script setup lang="ts">
import { computed, ref } from 'vue';
// Import necessary types (ensure these are exported from useChatState.ts or a dedicated types file)
import type { GroupedToolResponse, DisplayToolResponse } from './composables/useChatState';
// Import Icons needed for display
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ArrowPathIcon,
  XCircleIcon,
  CheckCircleIcon,
  ClipboardDocumentIcon,
  CalculatorIcon,
  CloudIcon,
  RectangleGroupIcon,
  BeakerIcon,
  ChatBubbleLeftEllipsisIcon, // For thoughts/content from sub-agent
  LightBulbIcon,
  SparklesIcon,
  DocumentTextIcon,
  AdjustmentsHorizontalIcon,
  CommandLineIcon,
  QuestionMarkCircleIcon,
  CpuChipIcon,
  ClipboardDocumentListIcon,
  AcademicCapIcon,
  WrenchScrewdriverIcon,
  ExclamationTriangleIcon,
  MagnifyingGlassIcon
} from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid, LightBulbIcon as LightBulbIconSolid } from '@heroicons/vue/24/solid';
// Import the new AgentTimelineDisplay component
import AgentTimelineDisplay from './AgentTimelineDisplay.vue';
// Note: Using AcademicCapIcon as brain icon substitute
import { marked } from 'marked';
import hljs from 'highlight.js';
// Only import TimelineEvent if specific subtypes are not needed for casting in script logic
import type { 
  TimelineEvent, 
  TimelineReasoningContentEvent, 
  TimelineThoughtEvent, 
  TimelineReflectionContentEvent, 
  TimelineReflectionStepEvent, 
  TimelineReflectionEndEvent, 
  TimelineReflectionStartEvent,
  TimelineRefinementStartEvent, // Make sure these are exported from useToolStateandLogic if used here
  TimelineRefinementContentEvent,
  TimelineRefinementEndEvent,
  TimelineReasoningStartEvent,
  TimelineReasoningEndEvent,
  TimelineToolEvent,
  TimelinePlanningStartEvent,
  TimelinePlanningContentEvent,
  TimelinePlanningEndEvent
  // We no longer need PlanResult, ThinkingResult, ReflectionResult, CognitivePhaseError here
  // as they are handled by AgentTimelineDisplay
} from './composables/useToolStateandLogic'; 

// --- Props ---
const props = defineProps<{
  groupedToolResponses: GroupedToolResponse[];
  expandedTools: { [key: string]: boolean };
  subAgentTimelines?: Record<string, {
    events: Array<TimelineEvent>; // Now uses the imported TimelineEvent
    status: 'in_progress' | 'completed' | 'error';
  }>;
  prettyPrintFn: (data: any) => string;
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleToolExpansion', groupId: string): void;
  (e: 'copyToClipboard', text: string): void;
  (e: 'retryToolCall', toolCall: DisplayToolResponse): void; // Define if retry happens here
}>();

// --- Local State ---
// These are no longer needed here as AgentTimelineDisplay handles its internal expansion states
// const expandedReasoningBlocks = ref<{ [key: string]: boolean }>({});
// const expandedReflectionBlocks = ref<{ [key: string]: boolean }>({});
// const expandedSubAgentSections = ref<{ [key: string]: boolean }>({});

// --- Configure marked ---
marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    code(code, language) {
      const validLanguage = language && hljs.getLanguage(language);
      const highlightedCode = validLanguage
        ? hljs.highlight(code, { language, ignoreIllegals: true }).value
        : hljs.highlightAuto(code).value;
      return `<pre class="bg-gray-100 p-3 rounded text-sm"><code>${highlightedCode}</code></pre>`;
    }
  }
});

// --- Local Helpers ---
const prettyPrint = props.prettyPrintFn;

// *** Reinstate getMarkedContent function ***
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[ToolDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};
// *** End reinstate ***

// Helper to determine icon based on group/call
const getToolTypeIcon = (iconName: string | null | undefined, itemType?: 'tool' | 'sub_agent' | 'reasoning' | 'reflection' | 'sub_agent_log' | 'task') => {
    if (itemType === 'reasoning') return LightBulbIcon;
    if (itemType === 'reflection') return AdjustmentsHorizontalIcon;
    if (itemType === 'sub_agent_log') return ChatBubbleLeftEllipsisIcon;
    if (itemType === 'task') return ClipboardDocumentListIcon;
    
    // For tool type icons
    switch (iconName?.toLowerCase()) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return CpuChipIcon; // Better icon for sub-agent delegation
        case 'salesforceagent': return CloudIcon; // For SalesforceAgent
        case 'run_soql_query': return CommandLineIcon; // Example, assign a specific icon if desired
        // Add more specific agent icons
        case 'masteragent': return CpuChipIcon;
        default: 
            // For unknown sub-agents, use a delegation icon instead of generic tool icon
            if (iconName && (iconName.toLowerCase().includes('agent') || iconName.toLowerCase().includes('subagent'))) {
                return CpuChipIcon; // CPU chip represents AI agent processing
            }
            return BeakerIcon; 
    }
};

const getStatusOrThoughtIcon = (itemType?: 'thought' | 'tool_status' | 'reasoning' | 'reflection' | 'assessment' | 'refinement_start' | 'refinement_end' | 'reflection_end_status', status?: string) => {
    if (itemType === 'thought') return ChatBubbleLeftEllipsisIcon;
    if (itemType === 'reasoning') return LightBulbIconSolid;
    if (itemType === 'reflection') return SparklesIconSolid;
    if (itemType === 'assessment') return AdjustmentsHorizontalIcon;
    if (itemType === 'refinement_start') return DocumentTextIcon;
    if (itemType === 'refinement_end' || itemType === 'reflection_end_status') return CheckCircleIcon;
    if (itemType === 'tool_status') {
        if (status === 'processing') return ArrowPathIcon;
        if (status === 'error') return XCircleIcon;
        if (status === 'completed') return CheckCircleIcon;
    }
    return BeakerIcon; // Fallback, though ideally this path isn't hit for status/thought
};

// Helper to safely get tool_activity data
const getToolDataFromTimelineEvent = (timelineEventData: any): DisplayToolResponse | null => {
    // Check for essential properties of a DisplayToolResponse-like object
    if (timelineEventData && typeof timelineEventData === 'object' && 'name' in timelineEventData && 'status' in timelineEventData) {
        return timelineEventData as DisplayToolResponse;
    }
    // console.warn("[ToolDisplay] Timeline event data does not conform to DisplayToolResponse structure", timelineEventData);
    return null;
}

// Helper for status color and text (copied from your provided file but ensure they exist)
const getStatusColor = (status: string | undefined, isNested: boolean = false) => {
  const baseClasses = 'border';
  if (status === 'error') return `${baseClasses} ${isNested ? 'bg-red-500 text-white border-red-600' : 'bg-red-50 text-red-700 border-red-200'}`;
  if (status === 'processing') return `${baseClasses} ${isNested ? 'bg-amber-500 text-white border-amber-600' : 'bg-amber-50 text-amber-700 border-amber-200'}`;
  if (status === 'completed') return `${baseClasses} ${isNested ? 'bg-emerald-500 text-white border-emerald-600' : 'bg-emerald-50 text-emerald-700 border-emerald-200'}`;
  if (status === 'mixed') return `${baseClasses} bg-orange-50 text-orange-700 border-orange-200`;
  return `${baseClasses} ${isNested ? 'bg-gray-400 text-white border-gray-500' : 'bg-gray-50 text-gray-700 border-gray-200'}`;
};

const getStatusText = (status: string | undefined) => {
  if (status === 'completed') return 'Done';
  if (status === 'error') return 'Error';
  if (status === 'processing') return 'Running';
  return 'Tool';
};

// --- Computed property to get combined timeline events for a sub-agent group ---
const getTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  return props.subAgentTimelines[groupId].events || []; // Directly return the events array
};

// Process reasoning chunks into a plan object
// This helper is likely NOT needed here anymore if AgentTimelineDisplay handles its own content parsing.
// However, if ToolDisplay itself renders any reasoning from Master Agent directly, it might be.
// For now, assuming it's for sub-agent display, so removing.
/*
const getReasoningPlan = (events: TimelineEvent[]) => {
  const reasoningStart = events.find(e => e.type === 'reasoning_start') as TimelineReasoningStartEvent | undefined;
  const reasoningChunks = events.filter(e => e.type === 'reasoning_chunk') as TimelineReasoningContentEvent[];
  const reasoningEnd = events.find(e => e.type === 'reasoning_end') as TimelineReasoningEndEvent | undefined;
  
  if (!reasoningStart && reasoningChunks.length === 0 && !reasoningEnd) return null;

  const fullContent = reasoningChunks.map(chunk => chunk.content).join('');
  try {
    const planData = JSON.parse(fullContent);
    if (planData && (typeof planData.thoughts === 'string' || Array.isArray(planData.plan))) {
        return { ...planData, id: reasoningStart?.id || `reasoning_${Date.now()}` };
    }
    return { raw: fullContent || "Processing reasoning...", id: reasoningStart?.id || `reasoning_${Date.now()}` };
  } catch {
    return { raw: fullContent || "Processing reasoning...", id: reasoningStart?.id || `reasoning_${Date.now()}` };
  }
};
*/

// Process reflection events
// Also likely not needed here if AgentTimelineDisplay handles it.
/*
const getReflectionInfo = (events: TimelineEvent[]) => {
  const reflectionEvents = events.filter(e => 
    ['reflection_start', 'reflection_step', 'reflection_content', 'refinement_start', 'refinement_content', 'refinement_end', 'reflection_end'].includes(e.type)
  );
  
  if (reflectionEvents.length === 0) return null;
  
  const reflectionStart = reflectionEvents.find(e => e.type === 'reflection_start') as TimelineReflectionStartEvent | undefined;
  
  return {
    hasReflection: true,
    events: reflectionEvents,
    id: reflectionStart?.id || `reflection_${Date.now()}`
  };
};
*/

// Format task delegation
const formatTaskDelegation = (args: any): string => {
  if (!args) return '';
  
  // Extract task_description specifically
  if (args.task_description) {
    return args.task_description;
  }
  
  // Fallback to showing all args if no task_description
  return prettyPrint(args);
};

// Parse reasoning content from a single event
// Not needed here, moved to AgentTimelineDisplay
/*
const parseReasoningContent = (event: TimelineEvent) => {
  if (event.type !== 'reasoning_chunk') return null;
  
  const content = (event as TimelineReasoningContentEvent).content;
  if (!content) return null;
  
  try {
    const parsed = JSON.parse(content);
    if (parsed && (typeof parsed.thoughts === 'string' || Array.isArray(parsed.plan))) {
      return parsed;
    }
    return null;
  } catch {
    return null;
  }
};
*/

// Format plan display
// Not needed here, AgentTimelineDisplay handles plan formatting
/*
const formatPlanDisplay = (plan: { thoughts?: string; plan?: string[]; raw?: string } | null) => {
  if (!plan) return "";
  if (plan.raw) return getMarkedContent(plan.raw); // Render raw content as markdown

  const parts = [];
  if (plan.thoughts) {
    parts.push(`**Reasoning:**\n${plan.thoughts}`);
  }
  if (plan.plan && Array.isArray(plan.plan)) {
    parts.push(`**Plan:**\n${plan.plan.map((step, i) => `${i + 1}. ${step}`).join('\n')}`);
  }
  return getMarkedContent(parts.join('\n\n'));
};
*/

// Helper to check if reasoning content should be shown
// Not needed here, internal to AgentTimelineDisplay's logic for its own sections
/*
const shouldShowReasoningContent = (event: TimelineEvent, events: TimelineEvent[]): boolean => {
  if (event.type !== 'reasoning_chunk') return false;
  
  // Find the most recent reasoning_start event before this chunk
  const eventIndex = events.findIndex(e => e.id === event.id);
  for (let i = eventIndex - 1; i >= 0; i--) {
    if (events[i].type === 'reasoning_start') {
      return expandedReasoningBlocks.value[events[i].id] ?? false;
    }
  }
  return false;
};
*/

// Helper to check if reasoning is expanded
// Not needed here
/*
const isReasoningExpanded = (event: TimelineEvent, events: TimelineEvent[]): boolean => {
  return shouldShowReasoningContent(event, events);
};
*/

// PARSING HELPERS (getParsedPlanForEvent, getParsedReasoningForEvent, getParsedReflectionForEvent)
// ARE NOW IN AgentTimelineDisplay.vue AND SHOULD BE REMOVED FROM HERE.

// Simple status indicators
const getStatusIcon = (status: string | undefined) => {
  if (status === 'completed') return CheckCircleIcon;
  if (status === 'error') return XCircleIcon;
  return WrenchScrewdriverIcon;
};

// Format result for display (This one IS used for top-level tool calls by MasterAgent)
const formatResult = (result: any): string => {
  if (!result) return 'No result';
  if (typeof result === 'string') return result;
  if (typeof result === 'object') {
    try {
      return JSON.stringify(result, null, 2);
    } catch {
      return String(result);
    }
  }
  return String(result);
};

// --- Sub-agent section toggle ---
// The toggleSubAgentSection that managed specific internal sections (planning, thinking, reflection)
// for a sub-agent's timeline has been effectively moved into AgentTimelineDisplay.vue.
// This ToolDisplay component uses `emit('toggleToolExpansion', group.id)` for the main tool/sub-agent blocks.

// --- Filtered timeline events (remove unnecessary start/end blocks) ---
// This is used to feed events to AgentTimelineDisplay.vue
const getFilteredTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  
  const allEvents = props.subAgentTimelines[groupId].events || [];
  
  // Group events by type and keep only the most meaningful ones
  const eventGroups: { [key: string]: TimelineEvent[] } = {};
  
  allEvents.forEach(event => {
    const groupKey = event.type.split('_')[0]; // planning, reasoning, reflection, etc.
    if (!eventGroups[groupKey]) {
      eventGroups[groupKey] = [];
    }
    eventGroups[groupKey].push(event);
  });
  
  const filteredEvents: TimelineEvent[] = [];
  
  // For each group, pick the most representative event
  Object.entries(eventGroups).forEach(([groupKey, events]) => {
    if (groupKey === 'planning') {
      // Use the content event if available, otherwise skip
      const contentEvent = events.find(e => e.type === 'planning_content');
      if (contentEvent) filteredEvents.push(contentEvent);
    } else if (groupKey === 'reasoning') {
      // Use the chunk event if available, otherwise skip
      const chunkEvent = events.find(e => e.type === 'reasoning_chunk');
      if (chunkEvent) filteredEvents.push(chunkEvent);
    } else if (groupKey === 'reflection') {
      // Use the content event if available, otherwise skip
      const contentEvent = events.find(e => e.type === 'reflection_content');
      if (contentEvent) filteredEvents.push(contentEvent);
    } else if (groupKey === 'tool' || groupKey === 'thought') {
      // Keep all tool and thought events
      filteredEvents.push(...events);
    }
    // Explicitly add request if it's the first event and a 'thought'
    // This is typically handled by AgentTimelineDisplay now, but check if any top-level request thought needs to be preserved here
    // For sub-agents, the first event is often the MasterAgent's request added in useToolStateAndLogic.
    // AgentTimelineDisplay should render its received `timelineEvents` as is.
  });
  
  // Sort chronologically by timestamp if available, otherwise by original order
  // The existing sort logic in ToolDisplay was basic (prioritizing completed thoughts at end)
  // AgentTimelineDisplay receives events that are generally in order.
  // If more complex sorting is needed per timeline, it can be added to AgentTimelineDisplay or here.
  // For now, rely on the order from useToolStateAndLogic and the filtering above.
  const sortedEvents = filteredEvents.sort((a, b) => {
    const getTimestamp = (event: TimelineEvent): number => {
        if ('timestamp_start' in event && typeof (event as any).timestamp_start === 'number') return (event as any).timestamp_start;
        if ('timestamp' in event && typeof (event as any).timestamp === 'string') return new Date((event as any).timestamp).getTime();
        if ('data' in event && (event as any).data && typeof (event as any).data.timestamp_start === 'number') return (event as any).data.timestamp_start;
        return 0; // Fallback for events without a clear timestamp for sorting
    };
    return getTimestamp(a) - getTimestamp(b);
  });

  // Ensure the initial request (if it's a 'thought' type from the subAgentTimelines setup) is first.
  const firstEvent = allEvents[0];
  if (firstEvent && firstEvent.type === 'thought' && (firstEvent as TimelineThoughtEvent).content?.startsWith('**Request:**')) {
    if (!sortedEvents.find(e => e.id === firstEvent.id)) {
      return [firstEvent, ...sortedEvents];
    }
  }
  return sortedEvents;
};

</script>

<template>
  <!-- ChatGPT-inspired simple tool display -->
  <div class="space-y-2">
    <template v-for="group in groupedToolResponses" :key="group.id">
      <div class="border border-gray-200 rounded-lg overflow-hidden">
        
        <!-- Tool header - ChatGPT style -->
        <button
          @click="emit('toggleToolExpansion', group.id)"
          class="w-full flex items-center justify-between p-3 text-left hover:bg-gray-50 transition-colors"
        >
          <div class="flex items-center space-x-3">
            <!-- Simple icon -->
            <component 
              :is="getStatusIcon(group.status)" 
              class="h-4 w-4 text-gray-600" 
            />
            
            <!-- Tool name, call count, and status -->
            <div class="flex items-center space-x-2">
              <span class="text-sm font-medium text-gray-900">
                {{ group.name || 'Tool' }}
              </span>
              <!-- Show call count for multiple calls -->
              <span v-if="group.type === 'tool' && group.calls.length > 1" 
                    class="text-xs bg-gray-100 text-gray-600 px-2 py-0.5 rounded-full font-medium">
                {{ group.calls.length }} calls
              </span>
              <span class="text-xs text-gray-500">
                {{ getStatusText(group.status) }}
              </span>
            </div>
          </div>
          
          <!-- Expand/collapse arrow -->
          <component 
            :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" 
            class="h-4 w-4 text-gray-400" 
          />
        </button>

        <!-- Tool details - collapsible -->
        <div v-if="expandedTools[group.id]" class="border-t border-gray-200 bg-gray-50 p-3">
          <!-- Sub-agent timeline content -->
          <div v-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id">
            <!-- Master agent's request to the sub-agent -->
             <div v-if="group.subAgentCall?.arguments" class="bg-gray-50 rounded-lg p-3 border border-gray-200 mb-3">
                <div class="flex items-center gap-2 mb-2">
                  <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                          d="M17 8l4 4m0 0l-4 4m4-4H3" />
                  </svg>
                  <div class="text-xs font-medium text-gray-700">Request to {{ group.name }}</div>
                </div>
                <div class="text-sm text-gray-800 break-words">
                  <div class="mb-2">{{ group.subAgentCall.arguments.message || 'Request content' }}</div>
                  <div v-if="group.subAgentCall.arguments.additional_context" class="text-xs text-gray-600 pt-2 border-t border-gray-200">
                    <span class="font-medium">Additional Context:</span> {{ group.subAgentCall.arguments.additional_context }}
                  </div>
                </div>
              </div>
            
            <!-- Sub-agent timeline events - NOW DELEGATED TO AgentTimelineDisplay -->
            <AgentTimelineDisplay 
              v-if="group.subAgentCall?.tool_call_id && props.subAgentTimelines && props.subAgentTimelines[group.subAgentCall.tool_call_id]"
              :timelineEvents="getFilteredTimelineEventsForGroup(group.subAgentCall.tool_call_id)"
              :subAgentTimelines="props.subAgentTimelines || {}" 
              :parentGroupId="group.subAgentCall.tool_call_id"
              :nestingLevel="0"
            />
             <div v-else-if="group.subAgentCall?.tool_call_id && props.subAgentTimelines && !props.subAgentTimelines[group.subAgentCall.tool_call_id]" class="text-center py-4 text-gray-500 text-sm italic">
                Loading execution details for {{ group.name }}...
            </div>
            <div v-else class="text-center py-4 text-gray-500 text-sm italic">
                No execution details available for {{ group.name }}.
            </div>
          </div>
          
          <!-- Regular tool execution details - Enhanced for multiple calls -->
          <div v-if="group.type === 'tool'" class="space-y-3">
            <!-- Single call - simple display -->
            <template v-if="group.calls.length === 1">
              <template v-for="tool in group.calls" :key="tool.execution_id">
                
                <!-- Arguments -->
                <div v-if="tool.arguments && Object.keys(tool.arguments).length > 0" class="mb-3">
                  <div class="text-xs font-medium text-gray-600 mb-2">Arguments</div>
                  <div class="bg-white rounded-lg p-3 text-sm font-mono text-gray-700 border border-gray-200">
                    {{ JSON.stringify(tool.arguments, null, 2) }}
                  </div>
                </div>

                <!-- Result -->
                <div v-if="tool.result !== undefined && tool.result !== null" class="mb-3">
                  <div class="text-xs font-medium text-gray-600 mb-2">Result</div>
                  <div class="bg-white rounded-lg p-3 text-sm font-mono text-gray-700 border border-gray-200">
                    <div v-if="typeof tool.result === 'string'">
                      {{ tool.result }}
                    </div>
                    <pre v-else class="overflow-x-auto">{{ formatResult(tool.result) }}</pre>
                  </div>
                </div>

                <!-- Error -->
                <div v-if="tool.error" class="mb-3">
                  <div class="text-xs font-medium text-red-600 mb-2">Error</div>
                  <div class="bg-red-50 border border-red-200 rounded-lg p-3 text-sm text-red-700">
                    {{ typeof tool.error === 'string' ? tool.error : JSON.stringify(tool.error) }}
                  </div>
                </div>

              </template>
            </template>
            
            <!-- Multiple calls - enhanced card display -->
            <template v-else>
              <template v-for="(tool, index) in group.calls" :key="tool.execution_id">
                
                <!-- Individual call card -->
                <div class="bg-white rounded-lg border border-gray-200 overflow-hidden">
                  <!-- Call header -->
                  <div class="bg-gray-50 px-3 py-2 border-b border-gray-200">
                    <div class="flex items-center justify-between">
                      <div class="flex items-center space-x-2">
                        <span class="text-xs font-medium text-gray-700">Call {{ index + 1 }}</span>
                        <component 
                          :is="getStatusIcon(tool.status)" 
                          class="h-3 w-3"
                          :class="{
                            'text-green-600': tool.status === 'completed',
                            'text-red-600': tool.status === 'error',
                            'text-amber-600': tool.status === 'processing',
                            'text-gray-400': !tool.status
                          }"
                        />
                      </div>
                      <span class="text-xs text-gray-500">
                        {{ getStatusText(tool.status) }}
                      </span>
                    </div>
                  </div>
                  
                  <!-- Call content -->
                  <div class="p-3 space-y-3">
                    
                    <!-- Arguments -->
                    <div v-if="tool.arguments && Object.keys(tool.arguments).length > 0">
                      <div class="text-xs font-medium text-gray-600 mb-2">Arguments</div>
                      <div class="bg-gray-50 rounded p-2 text-sm font-mono text-gray-700 border border-gray-100">
                        {{ JSON.stringify(tool.arguments, null, 2) }}
                      </div>
                    </div>

                    <!-- Result -->
                    <div v-if="tool.result !== undefined && tool.result !== null">
                      <div class="text-xs font-medium text-gray-600 mb-2">Result</div>
                      <div class="bg-gray-50 rounded p-2 text-sm font-mono text-gray-700 border border-gray-100">
                        <div v-if="typeof tool.result === 'string'">
                          {{ tool.result }}
                        </div>
                        <pre v-else class="overflow-x-auto">{{ formatResult(tool.result) }}</pre>
                      </div>
                    </div>
                    <!-- Error -->
                    <div v-if="tool.error">
                      <div class="text-xs font-medium text-red-600 mb-2">Error</div>
                      <div class="bg-red-50 border border-red-200 rounded p-2 text-sm text-red-700">
                        {{ typeof tool.error === 'string' ? tool.error : JSON.stringify(tool.error) }}
                      </div>
                    </div>
                    
                  </div>
                </div>
              </template>
            </template>
          </div>
          
        </div>
      </div>
    </template>
  </div>
</template>

<style>
/* Simple prose styling for tool output */
.prose {
  color: #374151;
}

.prose p {
  margin: 0.5em 0;
}

/* Text wrapping and overflow handling */
.break-words {
  word-wrap: break-word;
  word-break: break-word;
  overflow-wrap: break-word;
  hyphens: auto;
}

.overflow-x-auto {
  overflow-x: auto;
  max-width: 100%;
}

/* Ensure code blocks don't overflow */
.prose pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style>
