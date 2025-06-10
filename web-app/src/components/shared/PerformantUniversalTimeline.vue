<template>
  <div 
    ref="containerRef"
    :style="containerStyle"
    class="performant-timeline"
  >
    <!-- Virtual scrolling spacer -->
    <div :style="spacerStyle">
      <!-- Only render visible timeline events -->
      <div 
        v-for="virtualItem in virtualItems" 
        :key="`virtual-${virtualItem.index}`"
        :style="getVirtualItem(virtualItem).style"
        class="virtual-timeline-item"
      >
        <!-- Lazy-loaded timeline event -->
        <TimelineEventRenderer
          v-if="shouldLoadEvent(virtualItem.index)"
          :event="getVirtualItem(virtualItem).item"
          :index="virtualItem.index"
          :nesting-level="nestingLevel"
          :parent-group-id="parentGroupId"
          :expanded-sections="expandedSections"
          :expanded-tools="expandedTools"
          @toggle-section="$emit('toggle-section', $event)"
          @toggle-tool="$emit('toggle-tool', $event)"
        />
        
        <!-- Skeleton placeholder for non-loaded items -->
        <TimelineEventSkeleton
          v-else
          :height="itemHeight"
        />
      </div>
    </div>
    
    <!-- Performance stats overlay (development only) -->
    <PerformanceStatsOverlay
      v-if="showPerformanceStats && isDevelopment"
      :virtual-stats="virtualScrollStats"
      :lazy-stats="lazyLoadingStats"
      :memo-stats="memoizationStats"
      class="absolute top-0 right-0 m-4"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch, onMounted } from 'vue'
import { useVirtualScrolling } from '@/composables/useVirtualScrolling'
import { useLazyLoading } from '@/composables/useLazyLoading'
import { useMemoryManagement, memoizedTimelineProcessing } from '@/utils/memoization'
import { isSupportedStage } from '@/utils/stageRegistry'

// Import child components
import TimelineEventRenderer from './TimelineEventRenderer.vue'
import TimelineEventSkeleton from './TimelineEventSkeleton.vue'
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

// Configuration
const itemHeight = props.virtualScrollConfig?.itemHeight || 100 // Average height per timeline event
const containerHeight = props.virtualScrollConfig?.containerHeight || 600
const overscan = props.virtualScrollConfig?.overscan || 5

const isDevelopment = import.meta.env.DEV

// Memoized chronological processing
const chronologicalEvents = computed(() => 
  memoizedTimelineProcessing(props.timelineEvents)
)

// Virtual scrolling setup
const {
  containerRef,
  virtualItems,
  totalHeight,
  offsetY,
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

// Lazy loading setup
const {
  registerLazyItem,
  shouldLoad,
  getLoadingStats
} = useLazyLoading({
  threshold: 0.1,
  rootMargin: '100px',
  triggerOnce: false // Allow re-loading when scrolling back
})

// Memory management
const {
  startPeriodicCleanup,
  getCacheStats
} = useMemoryManagement()

// Check if an event should be loaded
const shouldLoadEvent = (index: number): boolean => {
  const eventId = `timeline-event-${index}`
  return shouldLoad(eventId)
}

// Performance statistics
const virtualScrollStats = computed(() => getVirtualScrollStats())
const lazyLoadingStats = computed(() => getLoadingStats())
const memoizationStats = computed(() => getCacheStats())

// Register lazy loading for visible items
watch(virtualItems, (newItems) => {
  newItems.forEach((item) => {
    const eventId = `timeline-event-${item.index}`
    registerLazyItem(eventId)
  })
}, { immediate: true })

// Lifecycle
onMounted(() => {
  // Start memory cleanup
  startPeriodicCleanup()
  
  // Register initial visible items for lazy loading
  virtualItems.value.forEach((item) => {
    const eventId = `timeline-event-${item.index}`
    registerLazyItem(eventId)
  })
})

// Public methods for external control
defineExpose({
  scrollToIndex,
  getStats: () => ({
    virtualScroll: virtualScrollStats.value,
    lazyLoading: lazyLoadingStats.value,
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