<template>
  <div 
    ref="containerRef"
    class="performant-timeline"
  >
    <!-- Direct rendering without virtual scrolling for debugging -->
    <div v-for="(event, index) in chronologicalEvents" :key="event.id || index">
      <TimelineEventRenderer
        :event="event"
        :index="index"
        :nesting-level="nestingLevel"
        :parent-group-id="parentGroupId"
        :expanded-sections="expandedSections"
        :expanded-tools="expandedTools"
        :sub-agent-timelines="subAgentTimelines"
        @toggle-section="$emit('toggle-section', $event)"
        @toggle-tool="$emit('toggle-tool', $event)"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, onMounted } from 'vue'
import { useVirtualScrolling } from '@/composables/useVirtualScrolling'
import { useMemoryManagement, memoizedTimelineProcessing } from '@/utils/memoization'

import type { TimelineEvent, TimelineToolEvent } from '@/components/chat/composables/useToolStateandLogic'
import type { GroupedToolResponse } from '@/components/chat/composables/useChatState'

// Import child components
import TimelineEventRenderer from './TimelineEventRenderer.vue'
import PerformanceStatsOverlay from './PerformanceStatsOverlay.vue'

// Props
const props = defineProps<{
  timelineEvents: any[]
  subAgentTimelines?: Record<string, any>
  parentGroupId?: string
  nestingLevel?: number
  expandedSections?: Record<string, boolean>
  expandedTools?: Record<string, boolean>
  showPerformanceStats?: boolean
  virtualScrollConfig?: {
    itemHeight?: number
    containerHeight?: number
    overscan?: number
  }
}>()

// Emits
const emit = defineEmits<{
  'toggle-section': [payload: any]
  'toggle-tool': [payload: any]
}>()

// --- Event Grouping Logic (from AgentTimelineDisplay) ---
type TimelineToolGroupEvent = {
  id: string;
  type: 'timeline_tool_group';
  group: GroupedToolResponse;
  timestamp?: number;
};

const groupedEvents = computed((): Array<TimelineEvent | TimelineToolGroupEvent> => {
  const events = props.timelineEvents;
  
  if (!events) return [];
  const result: Array<TimelineEvent | TimelineToolGroupEvent> = [];
  let i = 0;
  while (i < events.length) {
    const event = events[i];

    if (event.type === 'tool') {
      const toolEvent = event as TimelineToolEvent;
      if (toolEvent.data.execution_context?.execution_level === 'sub_agent') {
        result.push(event);
        i++;
        continue;
      }
      
      const batch: TimelineToolEvent[] = [toolEvent];
      let j = i + 1;
      const batchId = toolEvent.data.tool_request_batch_id;

      if (batchId) {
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

      const toolGroup: GroupedToolResponse = {
        id: `sub-tool-group-${toolEvent.id}`,
        type: 'tool',
        name: calls.length > 1 ? `${calls.length} Tool Calls` : calls[0].name,
        icon: null,
        count: calls.length,
        status: status,
        calls: calls,
        subAgentCall: undefined,
      };
      
      const earliestTimestamp = Math.min(...batch.map(e => e.timestamp || Date.now()));
      
      result.push({
        id: toolGroup.id,
        type: 'timeline_tool_group',
        group: toolGroup,
        timestamp: earliestTimestamp,
      });

      i = j;
      continue;
    }

    result.push(event);
    i++;
  }
  return result;
});

// Configuration
const itemHeight = props.virtualScrollConfig?.itemHeight || 100 // Average height per timeline event
const containerHeight = props.virtualScrollConfig?.containerHeight || 600
const overscan = props.virtualScrollConfig?.overscan || 5

const isDevelopment = import.meta.env.DEV

// Memoized chronological processing, now with grouping
const chronologicalEvents = computed(() => 
  memoizedTimelineProcessing(groupedEvents.value)
)

// Virtual scrolling setup
const {
  containerRef,
  virtualItems,
  containerStyle,
  spacerStyle,
  getVirtualItem,
  scrollToIndex,
  getPerformanceStats: getVirtualScrollStats
} = useVirtualScrolling(chronologicalEvents.value, {
  itemHeight,
  containerHeight,
  overscan
})

// Memory management
const {
  startPeriodicCleanup,
  getCacheStats
} = useMemoryManagement()

// Performance statistics
const virtualScrollStats = computed(() => getVirtualScrollStats())
const memoizationStats = computed(() => getCacheStats())

// Lifecycle
onMounted(() => {
  // Start memory cleanup
  startPeriodicCleanup()
})

// Public methods for external control
defineExpose({
  scrollToIndex,
  getStats: () => ({
    virtualScroll: virtualScrollStats.value,
    lazyLoading: {},
    memoization: memoizationStats.value
  })
})
</script>

<style scoped>
.performant-timeline {
  position: relative;
  width: 100%;
}

.virtual-timeline-item {
  will-change: transform;
  contain: layout style paint;
}

/* Performance optimizations */
.performant-timeline * {
  /* Enable hardware acceleration for smooth scrolling */
  transform: translateZ(0);
}

/* Hide scrollbar in development for cleaner stats display */
.performant-timeline::-webkit-scrollbar {
  width: 8px;
}

.performant-timeline::-webkit-scrollbar-track {
  background: #f1f1f1;
  border-radius: 4px;
}

.performant-timeline::-webkit-scrollbar-thumb {
  background: #c1c1c1;
  border-radius: 4px;
}

.performant-timeline::-webkit-scrollbar-thumb:hover {
  background: #a8a8a8;
}
</style> 