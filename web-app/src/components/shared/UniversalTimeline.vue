<script setup lang="ts">
import { computed } from 'vue';

// Import unified systems
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import { isSupportedStage } from '@/utils/stageRegistry';

// Import components
import EnhancedStageBlock from './EnhancedStageBlock.vue';

// Import icons  
import { LightBulbIcon } from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  timelineEvents: any[];
  subAgentTimelines?: Record<string, any>;
  parentGroupId?: string; 
  nestingLevel?: number;
  expandedSections?: Record<string, boolean>;
  expandedTools?: Record<string, boolean>;
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleSection', sectionKey: string): void;
  (e: 'toggleTool', toolId: string): void;
}>();

// --- Utility Functions ---
import { getMarkedContent } from '@/utils/markdown';

// --- Parser Functions ---
const getParsedPlanForEvent = (parsedResult: any) => {
  if (!parsedResult) return null;
  if ('isError' in parsedResult && parsedResult.isError) {
    return { rawContent: parsedResult.originalContent ?? undefined, isError: true, errorMessage: parsedResult.message };
  }
  return parsedResult;
};

const getParsedReasoningForEvent = (parsedResult: any) => {
  if (!parsedResult) return null;
  if ('isError' in parsedResult && parsedResult.isError) {
    return { rawContent: parsedResult.originalContent ?? undefined, isError: true, errorMessage: parsedResult.message };
  }
  return parsedResult;
};

const getParsedReflectionForEvent = (parsedResult: any) => {
  if (!parsedResult) return null;
  if ('isError' in parsedResult && parsedResult.isError) {
    return { rawContent: parsedResult.originalContent ?? undefined, isError: true, errorMessage: parsedResult.message };
  }
  return parsedResult;
};

// --- Chronological Ordering ---
const chronologicalEvents = computed(() => {
  if (!props.timelineEvents) return [];
  
  return props.timelineEvents.sort((a, b) => {
    const timestampA = ('timestamp' in a) ? (a.timestamp || 0) : 0;
    const timestampB = ('timestamp' in b) ? (b.timestamp || 0) : 0;
    
    if (timestampA !== timestampB) {
      return timestampA - timestampB;
    }
    
    return a.id.localeCompare(b.id);
  });
});

// --- Event Handlers ---
const handleStageToggle = (stageType: string, eventId: string) => {
  const sectionKey = `${stageType}_${props.parentGroupId || 'main'}_${eventId}`;
  emit('toggleSection', sectionKey);
};

// --- Expansion State Helpers ---
const isStageExpanded = (stageType: string, eventId: string): boolean => {
  const sectionKey = `${stageType}_${props.parentGroupId || 'main'}_${eventId}`;
  return props.expandedSections?.[sectionKey] || false;
};
</script>

<template>
  <!-- EXACT nesting structure from AgentTimelineDisplay -->
  <div class="space-y-3" :class="{ 'ml-4': (nestingLevel || 0) > 0 }">
    <!-- EXACT nesting indicator -->
    <div v-if="(nestingLevel || 0) > 0" class="border-l-2 border-gray-200 pl-3">
      <span class="text-xs text-gray-500">Nested Execution (Level {{ nestingLevel }})</span>
    </div>

    <!-- CHRONOLOGICALLY ORDERED EVENTS -->
    <template v-for="event in chronologicalEvents" :key="event.id">
      
      <!-- UNIVERSAL STAGE HANDLING - Works for ANY supported stage type -->
      <EnhancedStageBlock
        v-if="isSupportedStage(event.type)"
        :stage-type="event.type"
        :stage-data="
          event.type === 'planning_content' ? getParsedPlanForEvent(event.parsedResult) :
          event.type === 'reasoning_chunk' ? getParsedReasoningForEvent(event.parsedResult) :
          event.type === 'reflection_content' ? getParsedReflectionForEvent(event.parsedResult) :
          null
        "
        :status="event.status"
        :is-expanded="isStageExpanded(event.type, event.id)"
        @toggle="handleStageToggle(event.type, event.id)"
      />
      
      <!-- THOUGHT EVENTS - EXACT styling preservation -->
      <div 
        v-if="event.type === 'thought' && event.status === 'completed'" 
        class="bg-gray-50 rounded-lg p-3 border border-gray-200">
        <div class="flex items-center gap-2 mb-2">
          <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                  d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
          </svg>
          <div class="text-xs font-medium text-gray-700">
            {{ event.content?.startsWith('**Request:**') ? 'Original Request' : 'Response / Thought' }}
          </div>
        </div>
        <div class="text-sm text-gray-800 prose prose-sm break-words" v-html="getMarkedContent(event.content || '')"></div>
      </div>
      
      <!-- STREAMING THOUGHT - EXACT styling preservation -->
      <div 
        v-if="event.type === 'thought' && event.status === 'streaming'" 
        class="bg-blue-50 rounded-lg p-3 border border-blue-200 text-blue-700">
        <div class="flex items-center gap-2 mb-2">
          <LightBulbIcon class="h-4 w-4 text-blue-500 animate-pulse" />
          <div class="text-xs font-medium status-text-animated">Thinking</div>
        </div>
        <div class="text-sm prose prose-sm break-words" v-html="getMarkedContent(event.content || '')"></div>
      </div>
      
    </template>
    
    <!-- EXACT empty state from AgentTimelineDisplay -->
    <div v-if="!chronologicalEvents || chronologicalEvents.length === 0" class="text-center py-4 text-gray-500 text-sm italic">
      No execution details available for this step.
    </div>
  </div>
</template>

<style scoped>
/* EXACT styling preservation from AgentTimelineDisplay.vue */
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