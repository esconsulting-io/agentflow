<template>
  <div 
    class="progress-item"
    :class="[
      `status-${progressStatus.type}`,
      { completed: isCompleted }
    ]"
  >
    <div class="progress-content">
      <!-- Progress Icon -->
      <div class="progress-icon">
        <component 
          :is="progressIcon" 
          class="w-4 h-4 transition-all duration-200"
          :class="progressStatus.color"
        />
      </div>
      
      <!-- Progress Message -->
      <div class="progress-message flex-1">
        <span class="text-sm text-gray-900">{{ progressMessage }}</span>
        
        <!-- Progress Percentage -->
        <div v-if="progressPercentage !== null" class="progress-bar mt-1">
          <div class="w-full bg-gray-200 rounded-full h-1.5">
            <div 
              class="bg-blue-500 h-1.5 rounded-full transition-all duration-300"
              :style="{ width: `${progressPercentage}%` }"
            ></div>
          </div>
          <span class="text-xs text-gray-500 mt-1">{{ progressPercentage }}%</span>
        </div>
      </div>
      
      <!-- Progress Status -->
      <div class="progress-status">
        <span 
          class="text-xs font-medium"
          :class="progressStatus.color"
        >
          {{ progressStatus.text }}
        </span>
      </div>
      
      <!-- Timestamp -->
      <div class="progress-timestamp">
        <span class="text-xs text-gray-400">
          {{ formatTimestamp(event.timestamp) }}
        </span>
      </div>
    </div>
    
    <!-- Progress Assets (if any) -->
    <div v-if="hasAssets" class="progress-assets mt-2">
      <div v-for="asset in progressAssets" :key="asset.id" class="asset-item">
        <!-- Asset rendering would go here -->
        <div class="text-xs text-gray-600">{{ asset.type }}: {{ asset.title }}</div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { 
  MagnifyingGlassIcon,
  PuzzlePieceIcon,
  CpuChipIcon,
  BeakerIcon,
  CheckCircleIcon,
  ExclamationTriangleIcon,
  XCircleIcon,
  ClockIcon
} from '@heroicons/vue/24/outline'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { ChunkState, ChunkStatus } from '@/types/enums'
// import { resolveExecutionStatus } from '@/utils/timelineProcessor' // Legacy function - component not used

interface Props {
  event: UnifiedTimelineEvent
}

const props = defineProps<Props>()

// Extract progress message from content
const progressMessage = computed(() => {
  const content = props.event.content
  if (typeof content === 'object' && content !== null && 'message' in content) {
    return content.message as string
  }
  return 'Processing...'
})

// Extract progress percentage
const progressPercentage = computed(() => {
  const content = props.event.content
  if (typeof content === 'object' && content !== null) {
    if ('percent_complete' in content && typeof content.percent_complete === 'number') {
      return Math.round(content.percent_complete * 100)
    }
    if ('percentage' in content && typeof content.percentage === 'number') {
      return Math.round(content.percentage)
    }
  }
  return null
})

// Extract progress assets
const progressAssets = computed(() => {
  const content = props.event.content
  if (typeof content === 'object' && content !== null && 'assets' in content && Array.isArray(content.assets)) {
    return content.assets
  }
  return []
})

const hasAssets = computed(() => progressAssets.value.length > 0)

// Determine if progress is completed
const isCompleted = computed(() => {
  return props.event.state === 'complete' || progressPercentage.value === 100
})

// Get progress status using the same resolution logic
const progressStatus = computed(() => {
  // Legacy function call - simplified inline logic for now
  const state = props.event.state
  const status = props.event.status
  
  return {
    type: state === ChunkState.COMPLETE ? 'completed' : status === ChunkStatus.ERROR ? 'error' : 'running',
    color: state === ChunkState.COMPLETE ? 'text-green-600' : status === ChunkStatus.ERROR ? 'text-red-600' : 'text-blue-600',
    text: state === ChunkState.COMPLETE ? 'Complete' : status === ChunkStatus.ERROR ? 'Error' : 'Running'
  }
})

// Get progress icon based on content or status
const progressIcon = computed(() => {
  const content = props.event.content
  
  // Use icon from content if available
  if (typeof content === 'object' && content !== null && 'icon' in content) {
    const iconName = content.icon as string
    switch (iconName) {
      case 'magnifying-glass':
        return MagnifyingGlassIcon
      case 'puzzle-piece':
        return PuzzlePieceIcon
      case 'brain':
        return CpuChipIcon
      case 'beaker':
        return BeakerIcon
      case 'check-circle':
        return CheckCircleIcon
      default:
        break
    }
  }
  
  // Fall back to status-based icon
  switch (progressStatus.value.type) {
    case 'completed':
      return CheckCircleIcon
    case 'error':
      return XCircleIcon
    case 'warning':
      return ExclamationTriangleIcon
    case 'running':
    case 'pending':
    default:
      return ClockIcon
  }
})

// Format timestamp for display
const formatTimestamp = (timestamp: string) => {
  const date = new Date(timestamp)
  return date.toLocaleTimeString('en-US', { 
    hour12: false, 
    hour: '2-digit', 
    minute: '2-digit', 
    second: '2-digit' 
  })
}
</script>

<style scoped>
/* Progress Item Styling */
.progress-item {
  @apply bg-gray-50 rounded-lg border border-gray-200 p-3 transition-all duration-200;
}

.progress-item.completed {
  @apply bg-green-50 border-green-200;
}

.progress-item.status-error {
  @apply bg-red-50 border-red-200;
}

.progress-item.status-warning {
  @apply bg-yellow-50 border-yellow-200;
}

.progress-content {
  @apply flex items-start gap-3;
}

.progress-icon {
  @apply flex-shrink-0 mt-0.5;
}

.progress-message {
  @apply flex-1 min-w-0;
}

.progress-status {
  @apply flex-shrink-0;
}

.progress-timestamp {
  @apply flex-shrink-0;
}

.progress-assets {
  @apply pl-7 space-y-1;
}

.asset-item {
  @apply bg-white rounded border border-gray-100 p-2;
}
</style> 