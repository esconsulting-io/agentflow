<template>
  <div class="unified-timeline">
    <!-- 🔧 Execution Containers (Tools + Sub-Agents) -->
    <ExecutionBlockComponent
      v-for="container in processedTimeline.executionContainers" 
      :key="container.callId"
      :container="container"
      :is-nested="isNested"
    />
    
    <!-- 💬 Master Agent Response (Special Treatment) -->
    <AgentResponseComponent
      v-if="processedTimeline.masterAgentResponse"
      :response="processedTimeline.masterAgentResponse"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, shallowRef, watchEffect } from 'vue'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { processTimelineEvents } from '@/utils/timelineProcessor'
import ExecutionBlockComponent from './ExecutionBlockComponent.vue'
import AgentResponseComponent from './AgentResponseComponent.vue'

interface Props {
  events: UnifiedTimelineEvent[]
  isNested?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  isNested: false
})

/**
 * SIMPLIFIED RENDERING LOGIC WITH STABLE UPDATES
 * 
 * Use shallowRef to prevent excessive re-rendering during streaming.
 * Only update when the events array changes significantly.
 */
const processedTimeline = shallowRef(processTimelineEvents(props.events))

// Update processed timeline when events change
watchEffect(() => {
  processedTimeline.value = processTimelineEvents(props.events)
})
</script>

<style scoped>
.unified-timeline {
  @apply w-full;
}

/* Compact spacing between tool containers, more space before agent response */
.unified-timeline :deep(.execution-block) {
  @apply mb-3;
}

.unified-timeline :deep(.agent-response-clean) {
  @apply mt-8 mb-0;
}
</style> 