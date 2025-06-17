<template>
  <div 
    class="stream-block"
    :class="[
      `status-${streamStatus}`,
      `stream-${firstEvent?.execution.type || 'tool'}`,
      { nested: isNested }
    ]"
  >
    <!-- Enhanced Clickable Stream Header -->
    <button
      @click="toggleExpansion"
      class="stream-header w-full text-left transition-all duration-200 group/header hover:bg-gradient-to-r hover:from-gray-100 hover:to-gray-50"
    >
      <component 
        :is="streamIcon" 
        class="w-5 h-5 transition-all duration-200 group-hover/header:scale-110"
        :class="streamIconColor"
      />
      
      <div class="flex-1 min-w-0">
        <div class="flex items-center gap-2">
          <span class="stream-title font-semibold text-gray-900 text-sm truncate">{{ streamTitle }}</span>
          
          <!-- Enhanced metadata badges -->
          <div class="flex items-center gap-1 flex-shrink-0">
            <!-- Duration badge for completed streams -->
            <span v-if="streamDuration && streamStatus === 'completed'" 
                  class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600 border border-gray-200">
              {{ streamDuration }}
            </span>
            
            <!-- Event count badge -->
            <span v-if="totalEventCount > 1" 
                  class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-blue-100 text-blue-700 border border-blue-200">
              {{ totalEventCount }} {{ totalEventCount === 1 ? 'event' : 'events' }}
            </span>
            
            <!-- Priority indicator -->
            <span v-if="streamPriority === 'high'" 
                  class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-orange-100 text-orange-700 border border-orange-200">
              Priority
            </span>
          </div>
        </div>
        
        <!-- Secondary info line -->
        <div v-if="hasSecondaryInfo" class="flex items-center gap-2 mt-1 text-xs text-gray-500">
          <span v-if="executionPath">{{ executionPath }}</span>
          <span v-if="streamDescription" class="truncate">{{ streamDescription }}</span>
        </div>
      </div>
      
      <!-- Enhanced status indicator -->
      <div class="flex items-center gap-2 flex-shrink-0">
        <span 
          class="stream-status"
          :class="`status-${streamStatus}`"
        >
          {{ getStatusText() }}<span v-if="streamStatus === 'running' || streamStatus === 'streaming'" class="animated-ellipsis"></span>
        </span>
        
        <!-- Progress indicator for running streams -->
        <div v-if="streamStatus === 'running' && progressPercentage !== null" 
             class="w-16 h-2 bg-gray-200 rounded-full overflow-hidden">
          <div 
            class="h-full bg-gradient-to-r from-blue-500 to-blue-600 transition-all duration-300 ease-out"
            :style="{ width: `${progressPercentage}%` }"
          ></div>
        </div>
        
        <!-- Expand/collapse chevron -->
        <component 
          :is="isExpanded ? ChevronDownIcon : ChevronRightIcon" 
          class="h-5 w-5 text-gray-400 transition-all duration-200 group-hover/header:text-gray-600 group-hover/header:scale-110" 
        />
      </div>
    </button>

    <!-- Enhanced Expandable Content Area -->
    <div v-if="isExpanded" class="stream-content">
      
      <!-- Input Section -->
      <div v-if="inputEvents.length > 0" class="stream-section">
        <div class="section-header">
          <div class="flex items-center gap-2">
            <div class="w-2 h-2 rounded-full bg-gray-400"></div>
            <span class="text-xs font-semibold text-gray-700 uppercase tracking-wide">Input</span>
          </div>
        </div>
        <div class="section-content">
          <div v-for="event in inputEvents" :key="event.call_id + '-input'" class="animate-fade-in">
            <GenericComponentRegistry :event="event" />
          </div>
        </div>
      </div>

      <!-- Enhanced Progress Section -->
      <div v-if="progressEvents.length > 0" class="stream-section">
        <div class="section-header">
          <div class="flex items-center gap-2">
            <div class="w-2 h-2 rounded-full bg-blue-500 animate-pulse-gentle"></div>
            <span class="text-xs font-semibold text-blue-700 uppercase tracking-wide">Progress</span>
            <span v-if="progressPercentage !== null" class="text-xs text-blue-600 font-medium">
              {{ progressPercentage }}%
            </span>
          </div>
          <!-- Progress timeline for multiple progress events -->
          <div v-if="progressEvents.length > 1" class="mt-2">
            <div class="flex items-center gap-1">
              <div 
                v-for="(event, index) in progressEvents" 
                :key="event.call_id"
                class="flex-1 h-1 rounded-full transition-all duration-300"
                :class="index <= currentProgressIndex ? 'bg-blue-500' : 'bg-gray-200'"
              ></div>
            </div>
          </div>
        </div>
        <div class="section-content">
          <div v-for="event in progressEvents" :key="event.call_id + '-progress'" class="animate-slide-in">
            <GenericComponentRegistry :event="event" />
          </div>
        </div>
      </div>

      <!-- Enhanced Results Section -->
      <div v-if="hasAccumulatedText || nonTextResultEvents.length > 0" class="stream-section">
        <div class="section-header">
          <div class="flex items-center gap-2">
            <div class="w-2 h-2 rounded-full bg-emerald-500"></div>
            <span class="text-xs font-semibold text-emerald-700 uppercase tracking-wide">Results</span>
            <span v-if="resultCount > 1" class="text-xs text-emerald-600 font-medium">
              {{ resultCount }} {{ resultCount === 1 ? 'result' : 'results' }}
            </span>
          </div>
        </div>
        <div class="section-content">
          <!-- Enhanced Accumulated Text Response -->
          <div v-if="hasAccumulatedText" class="result-card animate-fade-in">
            <div class="result-header bg-gradient-to-r from-emerald-50 to-green-50 border-b border-emerald-200">
              <div class="flex items-center justify-between">
                <div class="flex items-center space-x-2">
                  <span class="text-xs font-semibold text-emerald-700 uppercase tracking-wide">Response</span>
                  <span class="text-xs text-emerald-600">{{ accumulatedText.length }} characters</span>
                </div>
                <button 
                  @click="copyToClipboard(accumulatedText)"
                  class="text-emerald-600 hover:text-emerald-700 transition-colors duration-150"
                  title="Copy to clipboard"
                >
                  <ClipboardIcon class="w-4 h-4" />
                </button>
              </div>
            </div>
            <div class="result-content">
              <div class="prose prose-sm max-w-none text-gray-900 leading-relaxed">
                {{ accumulatedText }}
              </div>
            </div>
          </div>
          
          <!-- Enhanced Other Result Events -->
          <div v-for="event in nonTextResultEvents" :key="event.call_id + '-result'" class="animate-slide-in-staggered">
            <GenericComponentRegistry :event="event" />
          </div>
        </div>
      </div>

      <!-- Enhanced Error Section -->
      <div v-if="errorEvent" class="stream-section">
        <div class="section-header">
          <div class="flex items-center gap-2">
            <div class="w-2 h-2 rounded-full bg-red-500 animate-pulse"></div>
            <span class="text-xs font-semibold text-red-900 uppercase tracking-wide">Error</span>
            <span class="text-xs text-red-700 font-medium">{{ errorEvent.timestamp }}</span>
          </div>
        </div>
        <div class="section-content">
          <div class="animate-shake-subtle">
            <GenericComponentRegistry :event="errorEvent" />
          </div>
        </div>
      </div>

      <!-- Enhanced Nested Streams -->
      <div v-if="hasNestedExecution" class="stream-section">
        <div class="section-header">
          <div class="flex items-center gap-2">
            <div class="w-2 h-2 rounded-full bg-purple-500"></div>
            <span class="text-xs font-semibold text-purple-700 uppercase tracking-wide">Nested Execution</span>
            <span v-if="nestedExecutionEvents.length > 0" class="text-xs text-purple-600 font-medium">
              {{ nestedExecutionEvents.length }} {{ nestedExecutionEvents.length === 1 ? 'call' : 'calls' }}
            </span>
          </div>
        </div>
        <div class="section-content">
          <!-- RECURSIVE TIMELINE: Use UnifiedTimeline instead of GenericComponentRegistry -->
          <div v-if="nestedExecutionEvents.length > 0" class="nested-timeline">
            <UnifiedTimeline 
              :events="nestedExecutionEvents" 
              :is-nested="true"
              class="nested-streams"
            />
          </div>
          <div v-else class="empty-state">
            <div class="flex items-center gap-2 text-sm text-gray-600">
              <CpuChipIcon class="w-4 h-4" />
              <span>Nested execution completed</span>
            </div>
          </div>
        </div>
      </div>
      
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { 
  WrenchIcon, 
  CpuChipIcon, 
  CircleStackIcon,
  ChevronDownIcon,
  ChevronRightIcon,
  ClipboardIcon
} from '@heroicons/vue/24/outline'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { ChunkStage, ChunkStatus, ExecutionType } from '@/types/enums'
import GenericComponentRegistry from '@/components/generic/GenericComponentRegistry.vue'
import UnifiedTimeline from '@/components/shared/timeline/UnifiedTimeline.vue'

interface Props {
  streamId: string
  events: UnifiedTimelineEvent[]           // All events for status detection
  visibleEvents?: UnifiedTimelineEvent[]   // Only events to display (optional)
  executionType?: ExecutionType
  isNested?: boolean
  defaultExpanded?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  executionType: ExecutionType.TOOL,
  isNested: false,
  defaultExpanded: undefined,
  visibleEvents: undefined  // Will default to using all events
})

// Expand/collapse state
const isExpanded = ref(false)

// Use visible events for display, all events for status detection
const eventsToDisplay = computed(() => props.visibleEvents || props.events)

// Sort events by timestamp for proper processing
const sortedEvents = computed(() => 
  [...props.events].sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())
)

const sortedVisibleEvents = computed(() => 
  [...eventsToDisplay.value].sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())
)

const firstEvent = computed(() => sortedEvents.value[0])
const lastEvent = computed(() => sortedEvents.value[sortedEvents.value.length - 1])

// Event categorization - use visible events for display sections
const inputEvents = computed(() => 
  sortedVisibleEvents.value.filter(e => e.stage === ChunkStage.INPUT)
)

const progressEvents = computed(() => 
  sortedVisibleEvents.value.filter(e => e.stage === ChunkStage.PROGRESS)
)

const resultEvents = computed(() => 
  sortedVisibleEvents.value.filter(e => e.stage === ChunkStage.RESULT || e.stage === ChunkStage.CONTENT)
)

// Enhanced metadata computed properties
const streamPriority = computed(() => firstEvent.value?.display_config?.priority || 'normal')

const streamDescription = computed(() => firstEvent.value?.display_config?.description)

const executionPath = computed(() => {
  if (!firstEvent.value) return null
  const parts = []
  if (firstEvent.value.parent_call_id) parts.push('nested')
  if (firstEvent.value.execution.type) parts.push(firstEvent.value.execution.type)
  return parts.length > 0 ? parts.join(' • ') : null
})

const hasSecondaryInfo = computed(() => executionPath.value || streamDescription.value)

// Enhanced progress tracking
const progressPercentage = computed(() => {
  const latestProgress = progressEvents.value[progressEvents.value.length - 1]
  if (!latestProgress?.content || typeof latestProgress.content !== 'object') return null
  
  const content = latestProgress.content as any
  if (typeof content.percentage === 'number') {
    return Math.round(content.percentage)
  }
  if (typeof content.progress === 'number') {
    return Math.round(content.progress * 100)
  }
  return null
})

const currentProgressIndex = computed(() => {
  return Math.max(0, progressEvents.value.length - 1)
})

// Enhanced duration calculation - use all events for accurate timing
const streamDuration = computed(() => {
  if (!firstEvent.value || !lastEvent.value) return null
  const start = new Date(firstEvent.value.timestamp)
  const end = new Date(lastEvent.value.timestamp)
  const diffMs = end.getTime() - start.getTime()
  
  if (diffMs < 1000) return `${diffMs}ms`
  if (diffMs < 60000) return `${(diffMs / 1000).toFixed(1)}s`
  return `${Math.round(diffMs / 60000)}m ${Math.round((diffMs % 60000) / 1000)}s`
})

// Result count - use visible events for display counting
const resultCount = computed(() => {
  let count = 0
  if (hasAccumulatedText.value) count++
  count += nonTextResultEvents.value.length
  return count
})

// Accumulate text content from streaming chunks - use visible events
const accumulatedText = computed(() => {
  const textChunks = resultEvents.value
    .filter(e => {
      const content = e.content
      return typeof content === 'object' && 
             content !== null && 
             'content' in content && 
             typeof content.content === 'string'
    })
    .map(e => (e.content as any).content)
    .join('')
  
  return textChunks
})

const hasAccumulatedText = computed(() => accumulatedText.value.length > 0)

const nonTextResultEvents = computed(() => {
  if (!hasAccumulatedText.value) return resultEvents.value
  
  return resultEvents.value.filter(e => {
    const content = e.content
    return !(typeof content === 'object' && 
             content !== null && 
             'content' in content && 
             typeof content.content === 'string')
  })
})

const errorEvent = computed(() => 
  sortedVisibleEvents.value.find(e => e.stage === ChunkStage.ERROR)
)

// Enhanced stream icon with color
const streamIcon = computed(() => {
  if (!firstEvent.value) return WrenchIcon
  
  const executionType = firstEvent.value.execution.type
  
  if (executionType === ExecutionType.TOOL) {
    return WrenchIcon
  } else if (executionType === ExecutionType.SUB_AGENT) {
    return CpuChipIcon
  } else {
    return CircleStackIcon
  }
})

const streamIconColor = computed(() => {
  if (streamStatus.value === 'error') return 'text-red-500'
  if (streamStatus.value === 'running') return 'text-blue-500'
  if (streamStatus.value === 'completed') return 'text-emerald-500'
  return 'text-gray-500'
})

// Copy to clipboard functionality
const copyToClipboard = async (text: string) => {
  try {
    await navigator.clipboard.writeText(text)
    // Could add a toast notification here
  } catch (err) {
    console.warn('Failed to copy to clipboard:', err)
  }
}

// Initialize expansion state
const initializeExpansion = () => {
  try {
    if (props.defaultExpanded !== undefined) {
      isExpanded.value = props.defaultExpanded
    } else {
      const hasError = errorEvent.value !== undefined
      const isSubAgent = firstEvent.value?.execution.type === ExecutionType.SUB_AGENT
      const isHighPriority = streamPriority.value === 'high'
      isExpanded.value = hasError || isSubAgent || isHighPriority
    }
  } catch (error) {
    console.warn('StreamBlockComponent: Failed to initialize expansion state', error)
    isExpanded.value = false
  }
}

const toggleExpansion = () => {
  isExpanded.value = !isExpanded.value
}

// Stream title
const streamTitle = computed(() => {
  if (!firstEvent.value) return 'Unknown Stream'
  
  if (firstEvent.value.display_config?.title) {
    return firstEvent.value.display_config.title
  }
  
  if (firstEvent.value.execution.type === ExecutionType.TOOL) {
    return firstEvent.value.execution.name.split('_').map((word: string) => 
      word.charAt(0).toUpperCase() + word.slice(1)
    ).join(' ')
  }
  
  if (firstEvent.value.execution.type === ExecutionType.SUB_AGENT) {
    return firstEvent.value.execution.name
  }
  
  return 'Agent Response'
})

// Stream status - ENHANCED: Use ALL events for accurate completion detection
const streamStatus = computed(() => {
  if (!sortedEvents.value.length) return 'unknown'
  
  // Check for explicit error in ANY event (including hidden ones)
  if (sortedEvents.value.some(e => e.stage === ChunkStage.ERROR)) {
    return 'error'
  }
  
  // SMART COMPLETION DETECTION using all events (including START/END)
  const hasStartEvent = sortedEvents.value.some(e => e.stage === ChunkStage.START)
  const hasEndEvent = sortedEvents.value.some(e => e.stage === ChunkStage.END)
  const hasResultEvents = resultEvents.value.length > 0
  const hasProgressEvents = progressEvents.value.length > 0
  
  // KEY FIX: If we have START and END events, the stream is definitively complete
  if (hasStartEvent && hasEndEvent) {
    // Check if the END event indicates completion or failure
    const endEvent = sortedEvents.value.find(e => e.stage === ChunkStage.END)
    if (endEvent?.status === ChunkStatus.FAILED) {
      return 'error'
    }
    return 'completed'
  }
  
  // Check for any explicitly completed chunks (including hidden ones)
  if (sortedEvents.value.some(e => e.status === ChunkStatus.COMPLETED)) {
    return 'completed'
  }
  
  // Check for running state (including hidden START events with RUNNING status)
  if (sortedEvents.value.some(e => e.status === ChunkStatus.RUNNING || e.stage === ChunkStage.PROGRESS)) {
    return 'running'
  }
  
  // Check for failed state
  if (sortedEvents.value.some(e => e.status === ChunkStatus.FAILED)) {
    return 'error'
  }
  
  // Fallback logic based on visible content
  if (hasResultEvents && !hasProgressEvents) {
    // If we have results but no active progress, likely completed
    return 'completed'
  }
  
  return 'streaming'
})

const getStatusText = () => {
  // Use the same logic as streamStatus computed property
  const status = streamStatus.value
  
  switch (status) {
    case 'error': return 'error'
    case 'completed': return 'completed'
    case 'running': return 'running'
    case 'streaming': return 'streaming'
    default: return 'unknown'
  }
}

const hasNestedExecution = computed(() => {
  if (!firstEvent.value) return false
  return firstEvent.value.execution.type === ExecutionType.SUB_AGENT
})

const nestedExecutionEvents = computed(() => {
  if (!firstEvent.value) return []
  return eventsToDisplay.value.filter(e => e.parent_call_id === firstEvent.value.call_id)
})

const totalEventCount = computed(() => eventsToDisplay.value.length)

// Initialize on mount
onMounted(() => {
  initializeExpansion()
})

// Watch for changes that might affect expansion
watch(() => [errorEvent.value, firstEvent.value], () => {
  if (props.defaultExpanded === undefined) {
    try {
      initializeExpansion()
    } catch (error) {
      console.warn('StreamBlockComponent: Failed to re-initialize expansion state', error)
    }
  }
}, { flush: 'post' })
</script>

<style scoped>
/* Enhanced base styling */
.stream-block {
  @apply bg-white rounded-xl border border-gray-200 shadow-sm hover:shadow-md transition-all duration-200 overflow-hidden mb-6;
  /* Hardware acceleration for smooth animations */
  transform: translateZ(0);
  will-change: transform, box-shadow;
}

/* Enhanced status-based styling */
.stream-block.status-running {
  @apply border-blue-200 bg-gradient-to-br from-blue-50/50 to-white;
  animation: gentle-pulse 3s ease-in-out infinite;
}

.stream-block.status-completed {
  @apply border-gray-200 bg-gradient-to-br from-emerald-50/30 to-white;
}

.stream-block.status-error {
  @apply border-red-200 bg-gradient-to-br from-red-50/50 to-white;
  animation: subtle-shake 0.5s ease-in-out;
}

.stream-block.status-streaming {
  @apply border-blue-200 bg-gradient-to-br from-blue-50/30 to-white;
}

/* Enhanced nesting styles */
.stream-block.nested {
  @apply ml-6 border-l-4 relative;
}

.stream-block.nested::before {
  content: '';
  @apply absolute left-0 top-0 bottom-0 w-1 bg-gradient-to-b opacity-50;
}

.stream-block.stream-tool::before {
  @apply from-blue-300 to-blue-500;
}

.stream-block.stream-sub_agent::before {
  @apply from-purple-300 to-purple-500;
}

.stream-block.stream-agent::before {
  @apply from-green-300 to-green-500;
}

/* Enhanced header styling */
.stream-header {
  @apply flex items-start gap-3 px-4 py-3 bg-gradient-to-r from-gray-50 to-gray-100 border-b border-gray-200 cursor-pointer;
  transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1);
}

.stream-header:hover {
  @apply shadow-sm;
  transform: translateY(-1px);
}

/* Enhanced content area */
.stream-content {
  @apply bg-gradient-to-br from-gray-50/30 to-white border-t border-gray-100 w-full overflow-hidden;
}

/* Enhanced section styling */
.stream-section {
  @apply border-b border-gray-100 last:border-b-0 w-full;
}

.section-header {
  @apply px-4 py-3 bg-gradient-to-r from-gray-50 to-white border-b border-gray-100;
}

.section-content {
  @apply p-4 space-y-3 w-full overflow-hidden;
}

/* Enhanced result card styling */
.result-card {
  @apply bg-white rounded-lg border border-gray-200 overflow-hidden shadow-sm;
}

.result-header {
  @apply px-4 py-2;
}

.result-content {
  @apply p-4;
}

/* Enhanced nested timeline */
.nested-timeline {
  @apply space-y-2 relative pl-4;
}

.nested-timeline::before {
  content: '';
  @apply absolute left-0 top-0 bottom-0 w-0.5 bg-gradient-to-b from-purple-300 to-purple-100;
}

/* Empty state styling */
.empty-state {
  @apply p-3 rounded-lg bg-gray-50 border border-gray-200;
}

/* Enhanced animations */
@keyframes gentle-pulse {
  0%, 100% { 
    box-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px 0 rgba(0, 0, 0, 0.06);
  }
  50% { 
    box-shadow: 0 4px 12px 0 rgba(59, 130, 246, 0.15), 0 2px 4px 0 rgba(59, 130, 246, 0.06);
  }
}

@keyframes subtle-shake {
  0%, 100% { transform: translateX(0); }
  25% { transform: translateX(-2px); }
  75% { transform: translateX(2px); }
}

@keyframes pulse-gentle {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.8; }
}

.animate-pulse-gentle {
  animation: pulse-gentle 2s ease-in-out infinite;
}

.animate-fade-in {
  animation: fade-in 0.4s ease-out;
}

.animate-slide-in {
  animation: slide-in 0.3s ease-out;
}

.animate-slide-in-staggered {
  animation: slide-in 0.3s ease-out;
  animation-delay: calc(var(--stagger-delay, 0) * 100ms);
}

.animate-shake-subtle {
  animation: subtle-shake 0.5s ease-in-out;
}

@keyframes fade-in {
  from { opacity: 0; transform: translateY(-4px); }
  to { opacity: 1; transform: translateY(0); }
}

@keyframes slide-in {
  from { opacity: 0; transform: translateX(-8px); }
  to { opacity: 1; transform: translateX(0); }
}

/* Animated ellipsis for loading states */
.animated-ellipsis::after {
  content: '';
  animation: ellipsis 1.5s infinite;
}

@keyframes ellipsis {
  0% { content: ''; }
  25% { content: '.'; }
  50% { content: '..'; }
  75% { content: '...'; }
}

/* Status badge styling */
.stream-status {
  @apply text-xs px-3 py-1 rounded-full font-medium transition-all duration-200 flex-shrink-0 border;
}

.stream-status.status-running {
  @apply bg-blue-100 text-blue-700 border-blue-200;
}

.stream-status.status-completed {
  @apply bg-emerald-100 text-emerald-700 border-emerald-200;
}

.stream-status.status-error {
  @apply bg-red-100 text-red-700 border-red-200;
}

.stream-status.status-streaming {
  @apply bg-blue-100 text-blue-700 border-blue-200;
}

/* Responsive design improvements */
@media (max-width: 640px) {
  .stream-header {
    @apply px-3 py-2 gap-2;
  }
  
  .section-header {
    @apply px-3 py-2;
  }
  
  .section-content {
    @apply p-3;
  }
  
  .stream-block.nested {
    @apply ml-3;
  }
}

/* Accessibility improvements */
.stream-header:focus-visible {
  @apply outline-none ring-2 ring-blue-500 ring-offset-2;
}

/* Prefers reduced motion support */
@media (prefers-reduced-motion: reduce) {
  .stream-block.status-running {
    animation: none;
  }
  
  .animate-pulse-gentle,
  .animate-fade-in,
  .animate-slide-in,
  .animate-slide-in-staggered,
  .animate-shake-subtle {
    animation: none;
  }
  
  .stream-header {
    transition: none;
  }
}
</style> 