<template>
  <div class="tool-progress-display">
    <!-- Collapsible Progress Header -->
    <button 
      @click="toggleExpanded"
      class="progress-header-button group w-full text-left"
    >
      <div class="flex items-center gap-2 flex-1">
        <component 
          :is="progressIcon"
          class="w-4 h-4 flex-shrink-0 transition-all duration-200"
          :class="iconColorClass"
        />
        <span class="font-medium text-gray-900">{{ progressPhase }}</span>
        <span class="text-sm text-gray-600">{{ progressMessage }}</span>
      </div>
      
      <div class="flex items-center gap-2 flex-shrink-0">
        <div v-if="percentComplete !== null" class="progress-percentage">
          {{ Math.round(percentComplete * 100) }}%
        </div>
        
        <component
          :is="isExpanded ? ChevronDownIcon : ChevronRightIcon"
          class="w-4 h-4 text-gray-400 transition-transform duration-200 group-hover:text-gray-600"
        />
      </div>
    </button>

    <!-- Collapsible Content -->
    <div v-if="isExpanded" class="progress-content">
      <!-- Progress Bar -->
      <div v-if="percentComplete !== null" class="progress-bar-container">
        <div class="progress-bar-bg">
          <div 
            class="progress-bar-fill"
            :style="{ width: `${Math.round(percentComplete * 100)}%` }"
            :class="progressBarClass"
          ></div>
        </div>
      </div>

      <!-- Duration Display -->
      <div v-if="durationMs" class="duration-display">
        Duration: {{ formatDuration(durationMs) }}
      </div>

      <!-- Rich Assets Display -->
      <RichAssetDisplay 
        v-if="assets && assets.length > 0" 
        :assets="assets"
        :show-headers="false"
        class="mt-3"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { ChunkStage, ChunkStatus } from '@/types/enums'
import {
  ClockIcon,
  CheckCircleIcon,
  ExclamationTriangleIcon,
  CogIcon,
  PlayIcon,
  MagnifyingGlassIcon,
  LightBulbIcon,
  BeakerIcon,
  PuzzlePieceIcon,
  ChevronDownIcon,
  ChevronRightIcon
} from '@heroicons/vue/24/outline'
import RichAssetDisplay from '@/components/shared/content/RichAssetDisplay.vue'

interface Props {
  event: UnifiedTimelineEvent
}

const props = defineProps<Props>()

// Collapsible state
const isExpanded = ref(false)

function toggleExpanded() {
  isExpanded.value = !isExpanded.value
}

// ToolProgress interface matching backend
interface ToolProgress {
  icon?: string
  message: string
  assets?: Array<any>
  duration_ms?: number
  percent_complete?: number
}

// Extract ToolProgress data from event content
const toolProgress = computed((): ToolProgress | null => {
  if (props.event?.stage !== ChunkStage.PROGRESS) return null
  
  const content = props.event.content
  if (typeof content === 'object' && content !== null) {
    return content as ToolProgress
  }
  
  return null
})

// Progress properties
const progressMessage = computed(() => toolProgress.value?.message || '')
const percentComplete = computed(() => toolProgress.value?.percent_complete || null)
const durationMs = computed(() => toolProgress.value?.duration_ms || null)
const assets = computed(() => toolProgress.value?.assets || null)

// Display properties with improved phase ID extraction
const progressPhase = computed(() => {
  // Try to get phase_id from display_config first (it might not be in our type definition yet)
  const displayConfig = props.event?.display_config as any
  const phaseId = displayConfig?.phase_id
  if (phaseId && typeof phaseId === 'string') {
    // Convert phase_id to readable format
    return phaseId.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
  }
  
  return props.event?.display_config?.title || 
         props.event?.execution?.name ||
         'Progress'
})

const progressIcon = computed(() => {
  const iconHint = toolProgress.value?.icon
  const status = props.event?.status
  
  if (iconHint) {
    switch (iconHint.toLowerCase()) {
      case 'check':
      case 'check-circle':
      case 'complete':
        return CheckCircleIcon
      case 'error':
      case 'warning':
        return ExclamationTriangleIcon
      case 'play':
      case 'start':
        return PlayIcon
      case 'clock':
      case 'time':
        return ClockIcon
      case 'magnifying-glass':
      case 'search':
        return MagnifyingGlassIcon
      case 'lightbulb':
      case 'idea':
        return LightBulbIcon
      case 'beaker':
      case 'experiment':
        return BeakerIcon
      case 'puzzle-piece':
      case 'integration':
        return PuzzlePieceIcon
      default:
        return CogIcon
    }
  }
  
  // Use ChunkStatus for icon selection
  switch (status) {
    case ChunkStatus.COMPLETED:
      return CheckCircleIcon
    case ChunkStatus.FAILED:
      return ExclamationTriangleIcon
    case ChunkStatus.RUNNING:
      return PlayIcon
    default:
      return CogIcon
  }
})

const iconColorClass = computed(() => {
  const status = props.event?.status
  
  switch (status) {
    case ChunkStatus.COMPLETED:
      return 'text-green-500'
    case ChunkStatus.FAILED:
      return 'text-red-500'
    case ChunkStatus.RUNNING:
      return 'text-blue-500 animate-pulse'
    default:
      return 'text-gray-500'
  }
})

const progressBarClass = computed(() => {
  const status = props.event?.status
  
  switch (status) {
    case ChunkStatus.COMPLETED:
      return 'bg-gradient-to-r from-green-400 to-green-500'
    case ChunkStatus.FAILED:
      return 'bg-gradient-to-r from-red-400 to-red-500'
    case ChunkStatus.RUNNING:
      return 'bg-gradient-to-r from-blue-400 to-blue-500'
    default:
      return 'bg-gray-500'
  }
})

// Helper functions
function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  return `${(ms / 60000).toFixed(1)}m`
}
</script>

<style scoped>
.tool-progress-display {
  @apply bg-white border border-gray-200 rounded-lg overflow-hidden hover:border-gray-300 transition-all duration-200;
}

.progress-header-button {
  @apply flex items-center justify-between gap-3 px-4 py-3 hover:bg-gray-50 transition-colors duration-200;
}

.progress-percentage {
  @apply text-sm font-medium text-blue-600;
}

.progress-content {
  @apply px-4 pb-4 space-y-3 border-t border-gray-100 bg-gray-50/30;
}

.progress-bar-container {
  @apply w-full;
}

.progress-bar-bg {
  @apply w-full h-2 bg-gray-200 rounded-full overflow-hidden;
}

.progress-bar-fill {
  @apply h-full transition-all duration-500 ease-out;
}

.duration-display {
  @apply text-xs text-gray-500;
}

/* Subtle animations */
.progress-bar-fill {
  transition: width 0.5s ease-out;
}

.progress-header-button {
  transition: all 0.2s ease;
}

@media (prefers-reduced-motion: reduce) {
  .progress-bar-fill,
  .progress-header-button {
    transition: none;
  }
}
</style> 