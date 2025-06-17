<template>
  <div class="unified-timeline">
    <!-- Render call executions in proper hierarchy -->
    <StreamBlockComponent
      v-for="callGroup in hierarchicalCalls" 
      :key="callGroup.callId"
      :stream-id="callGroup.callId"
      :events="callGroup.allEvents"
      :visible-events="callGroup.visibleEvents"
      :execution-type="getCallExecutionType(callGroup.allEvents)"
      :is-nested="isNestedCall(callGroup.allEvents)"
      :default-expanded="getDefaultExpansion(callGroup.allEvents)"
    />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { groupEventsByCall, buildEventHierarchy } from '@/types/unifiedEvents'
import { ChunkStage, ChunkStatus, ExecutionType } from '@/types/enums'
import StreamBlockComponent from './StreamBlockComponent.vue'

interface Props {
  events: UnifiedTimelineEvent[]
  isNested?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  isNested: false
})

interface CallGroup {
  callId: string
  allEvents: UnifiedTimelineEvent[]
  visibleEvents: UnifiedTimelineEvent[]
  parentCallId?: string
  rootCallId: string
}

/**
 * Group events by call_id and organize in proper hierarchy
 * This creates the correct nested structure: planning -> tool -> reasoning -> agent response
 */
const hierarchicalCalls = computed(() => {
  // Group ALL events by call_id (including hidden ones)
  const allEventsGrouped = groupEventsByCall(props.events)
  
  // Create call groups with metadata
  const callGroups: CallGroup[] = []
  
  for (const [callId, allEvents] of allEventsGrouped) {
    // Filter for visible events (for display)
    const visibleEvents = allEvents.filter(event =>
      event.display_config?.show_in_timeline !== false
    )
    
    // Only include calls that have visible events to display
    if (visibleEvents.length > 0) {
      const firstEvent = allEvents[0]
      callGroups.push({
        callId,
        allEvents,
        visibleEvents,
        parentCallId: firstEvent?.parent_call_id,
        rootCallId: firstEvent?.root_call_id || callId
      })
    }
  }
  
  // Show sibling executions: root calls + direct children of root calls
  // This gives us the proper linear timeline: planning -> tool -> reasoning -> final response
  const timelineCalls = callGroups.filter(group => {
    // Show if no parent (root calls)
    if (!group.parentCallId) return true
    
    // Show if parent is a root call (direct children of root are siblings in timeline)
    const parentGroup = callGroups.find(other => other.callId === group.parentCallId)
    const isDirectChildOfRoot = parentGroup && !parentGroup.parentCallId
    
    return isDirectChildOfRoot
  })
  
  // Sort by timestamp of first event in each call
  return timelineCalls.sort((a, b) => {
    const timeA = new Date(a.visibleEvents[0]?.timestamp || 0).getTime()
    const timeB = new Date(b.visibleEvents[0]?.timestamp || 0).getTime()
    return timeA - timeB
  })
})

// Helper functions for call configuration (using all events for better detection)
const getCallExecutionType = (callEvents: UnifiedTimelineEvent[]): ExecutionType => {
  return callEvents[0]?.execution.type || ExecutionType.TOOL
}

const isNestedCall = (callEvents: UnifiedTimelineEvent[]): boolean => {
  if (props.isNested) return true
  const firstEvent = callEvents[0]
  return !!(firstEvent?.parent_call_id && firstEvent.parent_call_id !== firstEvent.root_call_id)
}

const getDefaultExpansion = (callEvents: UnifiedTimelineEvent[]): boolean => {
  // Auto-expand if there are errors (check all events, not just visible)
  const hasError = callEvents.some(e => e.stage === ChunkStage.ERROR || e.status === ChunkStatus.FAILED)
  
  // Auto-expand if it's a sub-agent
  const isSubAgent = callEvents[0]?.execution.type === ExecutionType.SUB_AGENT
  
  // Auto-expand if it's a top-level call (not nested)
  const isTopLevel = !isNestedCall(callEvents)
  
  return hasError || isSubAgent || isTopLevel
}
</script>

<style scoped>
.unified-timeline {
  @apply space-y-6 w-full; /* Increase space between items and ensure full width */
}

/* Ensure consistent spacing for all child components */
.unified-timeline > * {
  @apply mb-6 last:mb-0;
}
</style> 