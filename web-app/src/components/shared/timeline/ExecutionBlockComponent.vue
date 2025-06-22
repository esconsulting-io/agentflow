<template>
  <div 
    class="execution-block"
    :class="[
      `status-${container.status.type}`,
      `stream-${container.executionType}`,
      { nested: isNested }
    ]"
  >
    <!-- Clickable Execution Header -->
    <button
      @click="toggleExpansion"
      class="execution-header w-full text-left transition-all duration-200 group/header hover:bg-gradient-to-r hover:from-gray-100 hover:to-gray-50"
    >
      <component 
        :is="executionIcon" 
        class="w-5 h-5 transition-all duration-200 group-hover/header:scale-110"
        :class="getStatusColor(container.status.color)"
      />
      
      <div class="flex-1 min-w-0">
        <div class="flex items-center gap-2">
          <span class="execution-title font-semibold text-gray-900 text-sm truncate">
            {{ getExecutionTitle() }}
          </span>
          
          <div class="flex items-center gap-1 flex-shrink-0">
            <!-- Duration badge -->
            <span v-if="serverDuration" 
                  class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600 border border-gray-200">
              {{ serverDuration }}
            </span>
            
            <!-- Event count badge -->
            <span v-if="container.visibleEvents.length > 1" 
                  class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-blue-100 text-blue-700 border border-blue-200">
              {{ container.visibleEvents.length }} events
            </span>
          </div>
        </div>
      </div>
      
      <!-- Status indicator -->
      <div class="flex items-center gap-2 flex-shrink-0">
        <span 
          class="status-badge"
          :class="getStatusBadgeClass(container.status.type)"
        >
          {{ container.status.text }}<span v-if="container.status.type === 'running'" class="animated-ellipsis"></span>
        </span>
        
        <!-- Expand/collapse chevron -->
        <component 
          :is="isExpanded ? ChevronDownIcon : ChevronRightIcon" 
          class="h-5 w-5 text-gray-400 transition-all duration-200 group-hover/header:text-gray-600" 
        />
      </div>
    </button>

    <!-- Expandable Content Area -->
    <div v-if="isExpanded" class="execution-content">

      <!-- Mixed Events and Child Containers in Sequence Order -->
      <div class="execution-section">
        <div class="section-content">
          <div v-for="item in orderedItems" :key="item.key" class="animate-slide-in">
            <!-- Direct Event -->
            <GenericComponentRegistry v-if="item.type === 'event'" :event="item.data" />
            
            <!-- Child Container -->
            <div v-else-if="item.type === 'container'" class="nested-execution">
              <ExecutionBlockComponent
                :container="item.data"
                :is-nested="true"
              />
            </div>
          </div>
        </div>
      </div>
      
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { 
  WrenchIcon, 
  CpuChipIcon, 
  CircleStackIcon,
  ChevronDownIcon,
  ChevronRightIcon
} from '@heroicons/vue/24/outline'
import { useIconSystem } from '@/composables/useIconSystem'
import { ExecutionType } from '@/types/enums'
import GenericComponentRegistry from '@/components/generic/GenericComponentRegistry.vue'

// Legacy type definition for this component
interface ExecutionContainer {
  status: { type: string; text: string; color: string }
  executionType: string
  executionName: string
  duration?: number
  visibleEvents: any[]
  childContainers: any[]
  allEvents: any[]
  callId: string
  defaultExpanded: boolean
  icon?: string
}

interface Props {
  container: ExecutionContainer
  isNested?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  isNested: false
})

// Icon system composable
const { resolveIcon } = useIconSystem()

// Expand/collapse state
const isExpanded = ref(props.container.defaultExpanded)

const toggleExpansion = () => {
  isExpanded.value = !isExpanded.value
}

// Execution icon based on backend data or fallback to type
const executionIcon = computed(() => {
  // First priority: Use icon from backend START chunk
  if (props.container.icon) {
    const resolved = resolveIcon(props.container.icon, 'tool')
    return resolved.component
  }
  
  // Fallback to hardcoded icons based on execution type
  switch (props.container.executionType) {
    case ExecutionType.TOOL:
      return WrenchIcon
    case ExecutionType.SUB_AGENT:
      return CpuChipIcon
    default:
      return CircleStackIcon
  }
})

// Get status color class
const getStatusColor = (color: string) => {
  return `text-${color}-500`
}

// Get standardized status badge class
const getStatusBadgeClass = (statusType: string) => {
  switch (statusType) {
    case 'completed':
      return 'bg-emerald-50 text-emerald-700 border border-emerald-200'
    case 'running':
      return 'bg-blue-50 text-blue-700 border border-blue-200'
    case 'error':
      return 'bg-red-50 text-red-700 border border-red-200'
    case 'warning':
      return 'bg-yellow-50 text-yellow-700 border border-yellow-200'
    default:
      return 'bg-gray-50 text-gray-700 border border-gray-200'
  }
}

// Format execution title
const getExecutionTitle = () => {
  return props.container.executionName
    .split('_')
    .map((word: string) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ')
}

// Server-provided duration from container data
const serverDuration = computed(() => {
  // Check if container has server-calculated duration
  const durationMs = props.container.duration
  if (!durationMs) return null
  
  // Format duration consistently with TimelineContainer
  if (durationMs < 1000) return `${durationMs}ms`
  if (durationMs < 60000) return `${(durationMs / 1000).toFixed(1)}s`
  return `${Math.round(durationMs / 60000)}m ${Math.round((durationMs % 60000) / 1000)}s`
})

// Format duration (legacy function)
const formatDuration = (ms: number) => {
  if (ms < 1000) return `${ms}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  return `${Math.round(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`
}

// Create ordered list of events and child containers by sequence_id
const orderedItems = computed(() => {
  const items: Array<{
    key: string
    type: 'event' | 'container'
    data: any
    sequence_id: number
  }> = []
  
  // Add direct events
  for (const event of props.container.visibleEvents) {
    items.push({
      key: `event-${event.call_id}-${event.stage}`,
      type: 'event',
      data: event,
      sequence_id: event.sequence_id || 0
    })
  }
  
  // Add child containers (use their first event's sequence_id)
  for (const childContainer of props.container.childContainers) {
    const firstEventSequence = childContainer.allEvents[0]?.sequence_id || 0
    items.push({
      key: `container-${childContainer.callId}`,
      type: 'container', 
      data: childContainer,
      sequence_id: firstEventSequence
    })
  }
  
  // Sort by sequence_id
  return items.sort((a, b) => a.sequence_id - b.sequence_id)
})
</script>

<style scoped>
/* Execution Block Styling */
.execution-block {
  @apply bg-white rounded-lg border border-gray-200 shadow-sm hover:shadow-md transition-all duration-200 overflow-hidden;
}

.execution-block.nested {
  @apply bg-gray-50 border-gray-200 ml-4;
}

/* Header Styling */
.execution-header {
  @apply flex items-center gap-3 p-4 bg-gray-50/50 border-b border-gray-100;
}

/* Status Badge Styling */
.status-badge {
  @apply inline-flex items-center px-2 py-1 rounded-full text-xs font-medium;
}

/* Content Styling */
.execution-content {
  @apply divide-y divide-gray-100;
}

.execution-section {
  @apply p-4;
}

.section-header {
  @apply mb-3;
}

.section-content {
  @apply space-y-2;
}

.nested-execution {
  @apply space-y-4;
}

/* Removed old status border colors - now using standardized badges */

/* Animations */
.animated-ellipsis::after {
  @apply inline-block w-3;
  content: "";
  animation: ellipsis 1.5s infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  33% { content: "."; }
  66% { content: ".."; }
  100% { content: "..."; }
}

.animate-fade-in {
  animation: fadeIn 0.3s ease-in-out;
}

.animate-slide-in {
  animation: slideIn 0.3s ease-out;
}

.animate-pulse-gentle {
  animation: pulse 2s infinite;
}

@keyframes fadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}

@keyframes slideIn {
  from { transform: translateY(-10px); opacity: 0; }
  to { transform: translateY(0); opacity: 1; }
}
</style> 