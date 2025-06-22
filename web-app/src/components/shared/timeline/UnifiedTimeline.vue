<template>
  <div class="unified-timeline">
    <!-- 🔄 Global Status Indicator - Always visible, animated when active -->
    <div class="global-status-indicator">
      <div class="status-content">
        <div v-if="globalStatus.hasActiveOperations" class="status-dots">
          <div class="dot"></div>
          <div class="dot"></div>
          <div class="dot"></div>
        </div>
        <span class="status-text">Thought for a few seconds</span>
      </div>
    </div>
    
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

/* 🔄 Global Status Indicator - Subtle, always visible */
.global-status-indicator {
  @apply flex items-center justify-start py-2 mb-4;
  @apply text-gray-500;
}

.status-content {
  @apply flex items-center gap-2;
}

.status-dots {
  @apply flex gap-1;
}

.dot {
  @apply w-1.5 h-1.5 bg-gray-400 rounded-full;
  animation: pulse-dot 1.4s ease-in-out infinite both;
}

.dot:nth-child(1) { animation-delay: -0.32s; }
.dot:nth-child(2) { animation-delay: -0.16s; }
.dot:nth-child(3) { animation-delay: 0s; }

@keyframes pulse-dot {
  0%, 80%, 100% {
    transform: scale(0.6);
    opacity: 0.3;
  }
  40% {
    transform: scale(1);
    opacity: 0.8;
  }
}



.status-text {
  @apply text-xs text-gray-500;
}
</style> 