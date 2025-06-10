<script setup lang="ts">
import { computed, ref } from 'vue';
import type { 
  TimelineEvent, 
  TimelineReasoningContentEvent, 
  TimelineThoughtEvent, 
  TimelineReflectionContentEvent,
  TimelineToolEvent,
  TimelinePlanningContentEvent,
  PlanResult,
  ThinkingResult,
  ReflectionResult,
} from './composables/useToolStateandLogic';
import type { GroupedToolResponse, StreamingStageData } from './composables/useChatState';

// Import the component we will delegate to
import ToolDisplay from './ToolDisplay.vue';
import EnhancedStageBlock from '@/components/shared/EnhancedStageBlock.vue'; 

// Import Icons
import {
  LightBulbIcon,
} from '@heroicons/vue/24/outline';
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import { getMarkedContent } from '@/utils/markdown';

// --- Props ---
const props = defineProps<{
  timelineEvents: TimelineEvent[];
  subAgentTimelines: Record<string, {
    events: Array<TimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>;
  parentGroupId: string; 
  nestingLevel?: number; 
}>();

// --- Local State ---
const expandedSubAgentSections = ref<{ [key: string]: boolean }>({});
const expandedNestedTools = ref<{ [key: string]: boolean }>({}); // State for the nested ToolDisplay

const toggleNestedToolExpansion = (groupId: string) => {
  expandedNestedTools.value[groupId] = !expandedNestedTools.value[groupId];
};

// --- Unified Status System ---
const { getLegacyStatusConfig } = useUniversalDisplay();

const getSubAgentStatusDisplay = (status: string | undefined) => {
  return getLegacyStatusConfig(status || 'pending');
};

// --- Local Helpers ---

const prettyPrintForToolDisplay = (data: any): string => {
  if (typeof data === 'string') {
     try {
      return JSON.stringify(JSON.parse(data), null, 2);
    } catch (e) {
      return data;
    }
  }
  return JSON.stringify(data, null, 2);
};

const toggleSubAgentSection = (sectionType: string, groupId: string) => {
  const key = `${sectionType}_${groupId}`;
  expandedSubAgentSections.value[key] = !expandedSubAgentSections.value[key];
};

// --- Sub-Agent Event to StreamingStageData Converters ---
const convertPlanningEventToStageData = (event: TimelinePlanningContentEvent): StreamingStageData => {
  const isStreaming = event.status === 'streaming';
  const content = event.content || '';
  
  if (isStreaming) {
    // While streaming, show content directly
    return {
      streamingContent: content,
      isStreaming: true,
      finalResult: undefined,
      error: undefined,
      isError: false
    };
  } else {
    // When completed, try to parse content or use parsedResult if available
    const finalResult = event.parsedResult as PlanResult | undefined;
    return {
      streamingContent: '',
      isStreaming: false,
      finalResult: finalResult || { thoughts: content, plan_steps: [], requires_plan: true } as PlanResult,
      error: undefined,
      isError: false
    };
  }
};

const convertReasoningEventToStageData = (event: TimelineReasoningContentEvent): StreamingStageData => {
  const isStreaming = event.status === 'streaming';
  const content = event.content || '';
  
  if (isStreaming) {
    // While streaming, show content directly
    return {
      streamingContent: content,
      isStreaming: true,
      finalResult: undefined,
      error: undefined,
      isError: false
    };
  } else {
    // When completed, try to parse content or use parsedResult if available
    const finalResult = event.parsedResult as ThinkingResult | undefined;
    return {
      streamingContent: '',
      isStreaming: false,
      finalResult: finalResult || { thoughts: content } as ThinkingResult,
      error: undefined,
      isError: false
    };
  }
};

const convertReflectionEventToStageData = (event: TimelineReflectionContentEvent): StreamingStageData => {
  const isStreaming = event.status?.includes('streaming') || false;
  const content = event.content || '';
  
  if (isStreaming) {
    // While streaming, show content directly
    return {
      streamingContent: content,
      isStreaming: true,
      finalResult: undefined,
      error: undefined,
      isError: false
    };
  } else {
    // When completed, try to parse content or use parsedResult if available
    const finalResult = event.parsedResult as ReflectionResult | undefined;
    return {
      streamingContent: '',
      isStreaming: false,
      finalResult: finalResult || { critique: content, is_adequate: false } as ReflectionResult,
      error: undefined,
      isError: false
    };
  }
};

// --- Grouping Logic ---
// This new event type will hold the data needed by ToolDisplay
type TimelineToolGroupEvent = {
  id: string;
  type: 'timeline_tool_group';
  group: GroupedToolResponse;
  timestamp?: number; // Add timestamp for chronological ordering
};

const processedEvents = computed((): Array<TimelineEvent | TimelineToolGroupEvent> => {
  const events = props.timelineEvents;
  if (!events) return [];
  const result: Array<TimelineEvent | TimelineToolGroupEvent> = [];
  let i = 0;
  while (i < events.length) {
    const event = events[i];

    if (event.type === 'tool') {
      const toolEvent = event as TimelineToolEvent;

      // If it's a sub-agent call, let it pass through to be handled by the recursive logic
      if (toolEvent.data.execution_context?.execution_level === 'sub_agent') {
        result.push(event);
        i++;
        continue;
      }
      
      const batch: TimelineToolEvent[] = [toolEvent];
      let j = i + 1;
      const batchId = toolEvent.data.tool_request_batch_id;

      if (batchId) {
        // Find all subsequent tools in the same batch
        while (j < events.length && events[j].type === 'tool') {
          const lookaheadEvent = events[j] as TimelineToolEvent;
          if (lookaheadEvent.data.tool_request_batch_id === batchId && lookaheadEvent.data.execution_context?.execution_level !== 'sub_agent') {
            batch.push(lookaheadEvent);
            j++;
          } else {
            break;
          }
        }
      }

      const calls = batch.map(e => e.data);
      const status = calls.some(c => c.status === 'error') ? 'error' :
                     calls.some(c => c.status === 'processing') ? 'processing' :
                     calls.every(c => c.status === 'completed') ? 'completed' : 'mixed';

      // Create a single group that matches the `GroupedToolResponse` structure.
      const toolGroup: GroupedToolResponse = {
        id: `sub-tool-group-${toolEvent.id}`,
        type: 'tool',
        name: calls.length > 1 ? `${calls.length} Tool Calls` : calls[0].name,
        icon: null, // No specific icon for a group
        count: calls.length,
        status: status,
        calls: calls,
        subAgentCall: undefined, // Not a sub-agent invocation itself
      };
      
      // Get the earliest timestamp from the tool events in this batch
      const earliestTimestamp = Math.min(...batch.map(e => e.timestamp || Date.now()));
      
      result.push({
        id: toolGroup.id,
        type: 'timeline_tool_group',
        group: toolGroup,
        timestamp: earliestTimestamp,
      });

      // Set the first tool group to be expanded by default
      if (Object.keys(expandedNestedTools.value).length === 0) {
        expandedNestedTools.value[toolGroup.id] = true;
      }

      i = j; // Move index past the processed batch
      continue;
    }

    result.push(event);
    i++;
  }
  return result;
});

const filteredEvents = computed(() => {
  // Sort events chronologically by timestamp for proper ordering
  return processedEvents.value.sort((a, b) => {
    // Get timestamps, defaulting to 0 if not available
    const timestampA = ('timestamp' in a) ? (a.timestamp || 0) : 0;
    const timestampB = ('timestamp' in b) ? (b.timestamp || 0) : 0;
    
    // Sort by timestamp ascending (earliest first)
    if (timestampA !== timestampB) {
      return timestampA - timestampB;
    }
    
    // If timestamps are equal, maintain original order by comparing IDs
    return a.id.localeCompare(b.id);
  });
});
</script>

<template>
  <div class="space-y-3" :class="{ 'ml-4': (nestingLevel || 0) > 0 }">
    <div v-if="(nestingLevel || 0) > 0" class="border-l-2 border-gray-200 pl-3">
      <span class="text-xs text-gray-500">Nested Execution (Level {{ nestingLevel }})</span>
    </div>

    <template v-for="event in filteredEvents" :key="event.id">
      <!-- NEW: Unified Planning Section using EnhancedStageBlock -->
      <EnhancedStageBlock
        v-if="event.type === 'planning_content'"
        stage-type="planning_content"
        :stage-data="convertPlanningEventToStageData(event as TimelinePlanningContentEvent)"
        :status="(event as TimelinePlanningContentEvent).status"
        :is-expanded="expandedSubAgentSections[`planning_${parentGroupId}_${event.id}`] || false"
        @toggle="toggleSubAgentSection('planning', parentGroupId + '_' + event.id)"
      />
      
      <!-- NEW: Unified Reasoning Section using EnhancedStageBlock -->
      <EnhancedStageBlock
        v-if="event.type === 'reasoning_chunk'"
        stage-type="reasoning_chunk"
        :stage-data="convertReasoningEventToStageData(event as TimelineReasoningContentEvent)"
        :status="(event as TimelineReasoningContentEvent).status"
        :is-expanded="expandedSubAgentSections[`thinking_${parentGroupId}_${event.id}`] || false"
        @toggle="toggleSubAgentSection('thinking', parentGroupId + '_' + event.id)"
      />

      <!-- NEW: Unified Reflection Section using EnhancedStageBlock -->
      <EnhancedStageBlock
        v-if="event.type === 'reflection_content'"
        stage-type="reflection_content"
        :stage-data="convertReflectionEventToStageData(event as TimelineReflectionContentEvent)"
        :status="(event as TimelineReflectionContentEvent).status"
        :is-expanded="expandedSubAgentSections[`reflection_${parentGroupId}_${event.id}`] || false"
        @toggle="toggleSubAgentSection('reflection', parentGroupId + '_' + event.id)"
      />
      
      <!-- DELEGATE Tool Group rendering to ToolDisplay -->
      <div v-if="event.type === 'timeline_tool_group'">
        <ToolDisplay
          :groupedToolResponses="[(event as TimelineToolGroupEvent).group]"
          :expandedTools="expandedNestedTools"
          :subAgentTimelines="props.subAgentTimelines"
          :prettyPrintFn="prettyPrintForToolDisplay"
          @toggleToolExpansion="toggleNestedToolExpansion"
        />
      </div>
      
      <!-- Recursive Sub-Agent Call -->
      <div v-else-if="event.type === 'tool'">
        <div class="bg-white rounded-xl border border-gray-200 overflow-hidden p-4">
            <div class="text-sm font-medium text-gray-700 mb-2">
              Consulting Sub-Agent: {{ (event as TimelineToolEvent).data.name || 'Unknown Agent' }} 
              <span class="text-xs px-2 py-0.5 rounded-full ml-2" 
                    :class="[getSubAgentStatusDisplay(subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status).statusBadgeClasses, getSubAgentStatusDisplay(subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status).isAnimated ? 'status-text-animated' : '']">
                {{ getSubAgentStatusDisplay(subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status).statusText }}
              </span>
            </div>
            <AgentTimelineDisplay
              v-if="subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]"
              :timelineEvents="subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!].events"
              :subAgentTimelines="props.subAgentTimelines" 
              :parentGroupId="(event as TimelineToolEvent).data.tool_call_id!"
              :nestingLevel="(props.nestingLevel || 0) + 1" />
            <div v-else class="text-xs text-gray-500 italic">Loading sub-agent details...</div>
        </div>
      </div>
      
      <!-- Final sub-agent response / Thought -->
      <div v-if="event.type === 'thought' && (event as TimelineThoughtEvent).status === 'completed'" 
           class="bg-gray-50 rounded-lg p-3 border border-gray-200">
        <div class="flex items-center gap-2 mb-2">
           <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
             <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                   d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
           </svg>
          <div class="text-xs font-medium text-gray-700">
            {{ (event as TimelineThoughtEvent).content?.startsWith('**Request:**') ? 'Original Request' : 'Response / Thought' }}
          </div>
        </div>
        <div class="text-sm text-gray-800 prose prose-sm break-words" v-html="getMarkedContent((event as TimelineThoughtEvent).content || '')"></div>
      </div>
       <!-- Streaming thought -->
      <div v-if="event.type === 'thought' && (event as TimelineThoughtEvent).status === 'streaming'" 
           class="bg-blue-50 rounded-lg p-3 border border-blue-200 text-blue-700">
        <div class="flex items-center gap-2 mb-2">
          <LightBulbIcon class="h-4 w-4 text-blue-500 animate-pulse" />
          <div class="text-xs font-medium status-text-animated">Thinking</div>
        </div>
        <div class="text-sm prose prose-sm break-words" v-html="getMarkedContent((event as TimelineThoughtEvent).content || '')"></div>
      </div>
    </template>
    
    <div v-if="!filteredEvents || filteredEvents.length === 0" class="text-center py-4 text-gray-500 text-sm italic">
      No execution details available for this step.
    </div>
  </div>
</template>

<style scoped>
/* Add any specific styles for AgentTimelineDisplay if needed */
.prose {
  color: #374151;
}

.prose p {
  margin: 0.5em 0;
}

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

/* Animated ellipsis for processing states */
.animated-ellipsis {
  display: inline-block;
}

.animated-ellipsis::after {
  content: "";
  animation: ellipsis 1.5s infinite;
}

/* Status text animated for consistent ellipsis display */
.status-text-animated {
  position: relative;
}

.status-text-animated::after {
  content: "";
  position: absolute;
  left: 100%;
  animation: ellipsis 1.5s infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  25% { content: "."; }
  50% { content: ".."; }
  75% { content: "..."; }
  100% { content: ""; }
}

.prose pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 