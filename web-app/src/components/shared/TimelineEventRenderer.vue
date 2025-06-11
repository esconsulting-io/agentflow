<script setup lang="ts">
import { computed, ref } from 'vue';
import type { 
  TimelineEvent, 
  TimelineReasoningContentEvent, 
  TimelineThoughtEvent, 
  TimelineResultEvent,
  TimelineArgumentsEvent,
  TimelineIntermediateResultEvent,
  TimelineReflectionContentEvent,
  TimelineToolEvent,
  TimelinePlanningContentEvent,
  PlanResult,
  ThinkingResult,
  ReflectionResult,
} from '@/components/chat/composables/useToolStateandLogic';
import type { GroupedToolResponse, StreamingStageData } from '../chat/composables/useChatState';

// Import components
import ToolDisplay from '@/components/chat/ToolDisplay.vue'; 
import EnhancedStageBlock from '@/components/shared/EnhancedStageBlock.vue'; 
import PerformantUniversalTimeline from './PerformantUniversalTimeline.vue';

// Import Icons (LightBulbIcon removed - no longer needed)
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import { getMarkedContent } from '@/utils/markdown';

// --- Props ---
const props = defineProps<{
  event: TimelineEvent | any; // Can be TimelineEvent or TimelineToolGroupEvent
  index: number;
  nestingLevel: number;
  parentGroupId: string;
  expandedSections: Record<string, boolean>;
  expandedTools: Record<string, boolean>;
  subAgentTimelines?: Record<string, any>; // Add sub-agent timeline data
}>();

// --- Emits ---
const emit = defineEmits<{
  'toggle-section': [payload: any];
  'toggle-tool': [payload: any];
}>();

// --- Unified Status System ---
const { getLegacyStatusConfig } = useUniversalDisplay();

const getSubAgentStatusDisplay = (status: string | undefined) => {
  return getLegacyStatusConfig(status || 'pending');
};

// --- Local State ---
const expandedNestedTools = ref<{ [key: string]: boolean }>({});

const toggleNestedToolExpansion = (groupId: string) => {
  expandedNestedTools.value[groupId] = !expandedNestedTools.value[groupId];
  emit('toggle-tool', groupId);
};

const toggleSubAgentSection = (sectionType: string, groupId: string) => {
  const key = `${sectionType}_${groupId}`;
  emit('toggle-section', key);
};

// --- Helper Functions ---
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

// --- Event to StreamingStageData Converters ---
const convertPlanningEventToStageData = (event: TimelinePlanningContentEvent): StreamingStageData => {
  const isStreaming = event.status === 'streaming';
  const content = event.content || '';
  
  if (isStreaming) {
    return {
      streamingContent: content,
      isStreaming: true,
      finalResult: undefined,
      error: undefined,
      isError: false
    };
  } else {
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
    return {
      streamingContent: content,
      isStreaming: true,
      finalResult: undefined,
      error: undefined,
      isError: false
    };
  } else {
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
    return {
      streamingContent: content,
      isStreaming: true,
      finalResult: undefined,
      error: undefined,
      isError: false
    };
  } else {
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
</script>

<template>
  <div class="mb-4">
    <!-- Tool Group rendering -->
    <div v-if="event.type === 'timeline_tool_group'">
      <ToolDisplay
        :groupedToolResponses="[event.group]"
        :expandedTools="expandedTools"
        :subAgentTimelines="subAgentTimelines || {}"
        :prettyPrintFn="prettyPrintForToolDisplay"
        @toggleToolExpansion="toggleNestedToolExpansion"
      />
    </div>

    <!-- Planning Section -->
    <EnhancedStageBlock
      v-else-if="event.type === 'planning_content'"
      stage-type="planning_content"
      :stage-data="convertPlanningEventToStageData(event as TimelinePlanningContentEvent)"
      :status="(event as TimelinePlanningContentEvent).status"
      :is-expanded="expandedSections[`planning_${parentGroupId}_${event.id}`] || false"
      @toggle="toggleSubAgentSection('planning', parentGroupId + '_' + event.id)"
    />
    
    <!-- Reasoning Section -->
    <EnhancedStageBlock
      v-else-if="event.type === 'reasoning_chunk'"
      stage-type="reasoning_chunk"
      :stage-data="convertReasoningEventToStageData(event as TimelineReasoningContentEvent)"
      :status="(event as TimelineReasoningContentEvent).status"
      :is-expanded="expandedSections[`thinking_${parentGroupId}_${event.id}`] || false"
      @toggle="toggleSubAgentSection('thinking', parentGroupId + '_' + event.id)"
    />

    <!-- Reflection Section -->
    <EnhancedStageBlock
      v-else-if="event.type === 'reflection_content'"
      stage-type="reflection_content"
      :stage-data="convertReflectionEventToStageData(event as TimelineReflectionContentEvent)"
      :status="(event as TimelineReflectionContentEvent).status"
      :is-expanded="expandedSections[`reflection_${parentGroupId}_${event.id}`] || false"
      @toggle="toggleSubAgentSection('reflection', parentGroupId + '_' + event.id)"
    />
    
    <!-- Recursive Sub-Agent Call -->
    <div v-else-if="event.type === 'tool'">
      <div class="bg-white rounded-xl border border-gray-200 overflow-hidden p-4">
        <div class="text-sm font-medium text-gray-700 mb-2">
          Consulting Sub-Agent: {{ (event as TimelineToolEvent).data.name || 'Unknown Agent' }} 
          <span class="text-xs px-2 py-0.5 rounded-full ml-2" 
                :class="[getSubAgentStatusDisplay('completed').statusBadgeClasses]">
            {{ getSubAgentStatusDisplay('completed').statusText }}
          </span>
        </div>
        <!-- Recursive call to PerformantUniversalTimeline for nested sub-agents -->
        <PerformantUniversalTimeline
          v-if="(event as TimelineToolEvent).data.tool_call_id"
          :timelineEvents="subAgentTimelines?.[(event as TimelineToolEvent).data.tool_call_id!]?.events || []"
          :subAgentTimelines="subAgentTimelines || {}" 
          :parentGroupId="(event as TimelineToolEvent).data.tool_call_id!"
          :nestingLevel="nestingLevel + 1"
          :expandedSections="expandedSections"
          :expandedTools="expandedTools"
          @toggle-section="$emit('toggle-section', $event)"
          @toggle-tool="$emit('toggle-tool', $event)"
        />
      </div>
    </div>
    
    <!-- Arguments section as timeline event -->
    <div v-else-if="event.type === 'arguments'" 
         class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <div class="bg-gradient-to-r from-gray-50 to-gray-100 px-4 py-2 border-b border-gray-200">
        <div class="flex items-center space-x-2">
          <span class="text-xs font-semibold text-gray-700 uppercase tracking-wide">Arguments</span>
        </div>
      </div>
      <div class="p-4">
        <pre class="text-sm font-mono text-gray-700 whitespace-pre-wrap break-words bg-gray-50 rounded-lg p-3 border border-gray-200">{{ JSON.stringify((event as TimelineArgumentsEvent).arguments, null, 2) }}</pre>
      </div>
    </div>

    <!-- Intermediate Result (content before final response) -->
    <div v-else-if="event.type === 'intermediateResult'" 
         class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <div class="bg-gradient-to-r from-blue-50 to-indigo-50 px-4 py-2 border-b border-blue-200">
        <div class="flex items-center space-x-2">
          <span class="text-xs font-semibold text-blue-700 uppercase tracking-wide">Intermediate Result</span>
        </div>
      </div>
      <div class="p-4">
        <div class="p-3 rounded-lg border bg-gray-50 border-gray-200 max-h-96 overflow-y-auto">
          <div class="text-sm text-gray-700 prose prose-sm break-words" v-html="getMarkedContent((event as TimelineIntermediateResultEvent).content || '')"></div>
        </div>
      </div>
    </div>

    <!-- Thought (both completed and streaming use same styling) -->
    <div v-else-if="event.type === 'thought'" 
         class="bg-gray-50 rounded-lg p-3 border border-gray-200">
      <div class="flex items-center gap-2 mb-2">
         <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
           <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                 d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
         </svg>
        <div class="text-xs font-medium text-gray-700">
          {{ (event as TimelineThoughtEvent).content?.startsWith('**Request:**') ? 'Original Request' : 'Thought' }}
        </div>
      </div>
      <div class="text-sm text-gray-800 prose prose-sm break-words" v-html="getMarkedContent((event as TimelineThoughtEvent).content || '')"></div>
    </div>

    <!-- Final Result section as timeline event -->
    <div v-else-if="event.type === 'result'" 
         class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <div class="bg-gradient-to-r from-emerald-50 to-green-50 px-4 py-2 border-b border-emerald-200">
        <div class="flex items-center space-x-2">
          <span class="text-xs font-semibold text-emerald-700 uppercase tracking-wide">Final Result</span>
        </div>
      </div>
      <div class="p-4">
        <div class="p-3 rounded-lg border bg-gray-50 border-gray-200 max-h-96 overflow-y-auto">
          <div class="text-sm text-gray-700 prose prose-sm break-words" v-html="getMarkedContent((event as any).content || '')"></div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* Preserve exact styling from AgentTimelineDisplay.vue */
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

/* Removed animated ellipsis styles - no longer needed */

.prose pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 