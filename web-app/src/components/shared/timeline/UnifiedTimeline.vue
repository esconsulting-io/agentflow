<template>
  <div class="unified-timeline">
    <!-- 📦 Container-Based Rendering (Simplified) -->
    <TimelineContainer
      v-for="container in processedTimeline.containers" 
      :key="container.id"
      :container="container"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, shallowRef, watchEffect } from 'vue'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { processTimelineEvents } from '@/utils/timelineProcessor'
import TimelineContainer from './TimelineContainer.vue'

interface Props {
  events: UnifiedTimelineEvent[]
  isNested?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  isNested: false
})

/**
 * SIMPLIFIED RENDERING WITH STABLE UPDATES
 * 
 * Uses shallowRef for performance during streaming.
 * Delegates all complexity to processTimelineEvents.
 */
const processedTimeline = shallowRef(processTimelineEvents(props.events))

// Update when events change
watchEffect(() => {
  processedTimeline.value = processTimelineEvents(props.events)
})

/**
 * GLOBAL STATUS TRACKING
 * 
 * Real-time tracking of all active call_ids from any nesting level.
 * Shows ChatGPT-style animation with completion fallback.
 */
const globalStatus = computed(() => {
  const allEvents = props.events || []
  
  // Find all unique call_ids that have START chunks
  const startedCallIds = new Set(
    allEvents
      .filter(event => event.stage === 'start')
      .map(event => event.call_id)
  )
  
  // Find all unique call_ids that have END chunks
  const endedCallIds = new Set(
    allEvents
      .filter(event => event.stage === 'end')
      .map(event => event.call_id)
  )
  
  // Active operations are those that started but haven't ended
  const activeCallIds = Array.from(startedCallIds).filter(callId => !endedCallIds.has(callId))
  
  // Get active operation names for status text
  const activeOperations = allEvents
    .filter(event => event.stage === 'start' && activeCallIds.includes(event.call_id))
    .map(event => event.call_name || event.display_config?.title || 'Processing')
  
  const hasActiveOperations = activeCallIds.length > 0
  const hasAnyOperations = startedCallIds.size > 0
  const allOperationsComplete = hasAnyOperations && activeCallIds.length === 0
  
  // Status text based on active operations
  let statusText = 'Processing...'
  if (activeOperations.length === 1) {
    statusText = `Running ${activeOperations[0]}...`
  } else if (activeOperations.length > 1) {
    statusText = `Running ${activeOperations.length} operations...`
  }
  
  return {
    hasActiveOperations,
    showCompletionFallback: allOperationsComplete && !hasActiveOperations,
    statusText,
    activeCount: activeCallIds.length,
    activeOperations
  }
})
</script>

<style scoped>
.unified-timeline {
  @apply w-full space-y-3;
}

/* Clean, minimalist spacing that matches knowledge base pages */
.unified-timeline :deep(.timeline-container) {
  @apply mb-3 last:mb-0;
}

.unified-timeline :deep(.agent-response) {
  @apply mt-6 mb-0;
}
</style> 