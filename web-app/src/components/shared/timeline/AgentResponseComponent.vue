<template>
  <div class="agent-response-clean">
    <!-- Clean Response Content -->
    <div class="response-text">
      <div class="prose prose-lg max-w-none text-gray-900 leading-relaxed">
        {{ response.accumulatedText }}
        <span v-if="response.status.type === 'streaming'" class="streaming-cursor">|</span>
      </div>
    </div>
    
    <!-- Minimal metadata footer -->
    <div class="response-footer">
      <!-- Status and tools -->
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2">
          <!-- Status badge (only if not completed) -->
          <span 
            v-if="response.status.type !== 'completed'"
            class="status-badge inline-flex items-center px-2 py-1 rounded-full text-xs font-medium"
            :class="getStatusBadgeClass(response.status.type)"
          >
            {{ response.status.text }}<span v-if="response.status.type === 'streaming'" class="animated-ellipsis"></span>
          </span>
          
          <!-- Character count for completed responses -->
          <span v-if="response.status.type === 'completed' && response.accumulatedText.length > 0" class="text-xs text-gray-500">
            {{ response.accumulatedText.length }} characters
          </span>
        </div>
        
        <!-- Copy button -->
        <button 
          @click="copyToClipboard"
          class="copy-button text-gray-400 hover:text-gray-600 transition-colors duration-150 p-1 rounded"
          title="Copy response to clipboard"
        >
          <ClipboardIcon class="w-4 h-4" />
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
// REMOVED: computed - unused import
import { 
  ChatBubbleBottomCenterTextIcon,
  ClipboardIcon
} from '@heroicons/vue/24/outline'
import type { MasterAgentResponse } from '@/utils/timelineProcessor'

interface Props {
  response: MasterAgentResponse
}

const props = defineProps<Props>()

// Get status color class
const getStatusColor = (color: string) => {
  return `text-${color}-500`
}

// Get standardized status badge class (matches ExecutionBlockComponent)
const getStatusBadgeClass = (type: string) => {
  switch (type) {
    case 'completed':
      return 'bg-emerald-50 text-emerald-700 border border-emerald-200'
    case 'streaming':
      return 'bg-blue-50 text-blue-700 border border-blue-200'
    case 'error':
      return 'bg-red-50 text-red-700 border border-red-200'
    case 'warning':
      return 'bg-yellow-50 text-yellow-700 border border-yellow-200'
    default:
      return 'bg-gray-50 text-gray-700 border border-gray-200'
  }
}

// Copy to clipboard functionality
const copyToClipboard = async () => {
  try {
    await navigator.clipboard.writeText(props.response.accumulatedText)
    // Could add a toast notification here
  } catch (err) {
    console.warn('Failed to copy to clipboard:', err)
  }
}
</script>

<style scoped>
/* Clean Agent Response Styling */
.agent-response-clean {
  @apply mt-6 mb-8;
}

/* Response Text Styling */
.response-text {
  @apply mb-3;
}

.response-text .prose {
  @apply text-gray-900 text-base leading-relaxed;
}

/* Minimal Footer */
.response-footer {
  @apply pt-2;
}

/* Status Badge Styling */
.status-badge {
  @apply inline-flex items-center px-2 py-1 rounded-full text-xs font-medium;
}

.copy-button {
  @apply hover:bg-gray-100 transition-colors duration-150;
}

/* Streaming Animation */
.streaming-cursor {
  @apply inline-block w-0.5 h-5 bg-blue-500 ml-1;
  animation: blink 1s infinite;
}

.animated-ellipsis::after {
  @apply inline-block w-3;
  content: "";
  animation: ellipsis 1.5s infinite;
}

@keyframes blink {
  0%, 50% { opacity: 1; }
  51%, 100% { opacity: 0; }
}

@keyframes ellipsis {
  0% { content: ""; }
  33% { content: "."; }
  66% { content: ".."; }
  100% { content: "..."; }
}
</style> 