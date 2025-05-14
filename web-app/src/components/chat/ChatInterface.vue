<script setup lang="ts">
import { onMounted, onUnmounted } from 'vue'
import { debounce, DebouncedFunc } from 'lodash-es'
import { useChatState } from './composables/useChatState'
import { useToolStateAndLogic } from './composables/useToolStateandLogic'
import { useChatApiAndStream } from './composables/useChatApiAndStream'
import ChatInput from './ChatInput.vue'
import ChatMessageDisplay from './ChatMessageDisplay.vue'

const {
  messages,
  newMessage,
  isLoading,
  isRetrying,
} = useChatState()

const {
  expandedTools,
  subAgentTimelines,
  updateSubAgentContent,
  updateToolResponse,
  addToolCallPlaceholder,
  toggleToolResult,
  clearToolState
} = useToolStateAndLogic(messages)

const {
  activeToolCallInfo,
  hasFinalContentStarted,
  plannerState,
  sendMessage,
  retryToolCall,
  prettyPrint,
  clearPendingIndicator
} = useChatApiAndStream({
  messages,
  isLoading,
  isRetrying,
  newMessage,
  subAgentTimelines,
  addToolCallPlaceholder,
  updateToolResponse,
  updateSubAgentContent,
  clearToolState,
})

let debouncedSubmit: DebouncedFunc<() => Promise<void>> | null = null
const DEBOUNCE_MS = 300

onMounted(() => {
  debouncedSubmit = debounce(sendMessage, DEBOUNCE_MS)
})

onUnmounted(() => {
  if (debouncedSubmit) {
    debouncedSubmit.cancel()
  }
  clearPendingIndicator()
})
</script>

<template>
  <div class="flex flex-col h-full">
    <ChatMessageDisplay
      :messages="messages"
      :is-loading="isLoading"
      :active-tool-call-info="activeToolCallInfo"
      :expanded-tools="expandedTools"
      :sub-agent-timelines="subAgentTimelines"
      :has-final-content-started="hasFinalContentStarted"
      @toggle-tool-expansion="toggleToolResult"
      @retry-tool-call="retryToolCall"
      :pretty-print-fn="prettyPrint"
      :planner-state="plannerState"
    />

    <ChatInput
      v-model:newMessage="newMessage"
      :is-loading="isLoading"
      @submit-message="debouncedSubmit?.()"
    />

    <div v-if="plannerState.isPlanning && !plannerState.error" class="p-2 text-sm text-gray-600 border-t">
      <i>Planning...</i>
      <pre v-if="plannerState.accumulatedPlanText" class="mt-1 text-xs whitespace-pre-wrap bg-gray-50 p-1 rounded">{{ plannerState.accumulatedPlanText }}</pre>
    </div>
    <div v-if="plannerState.error" class="p-2 text-sm text-red-600 border-t">
      <p><b>Planner Error:</b> {{ typeof plannerState.error === 'string' ? plannerState.error : plannerState.error.message }}</p>
      <pre v-if="typeof plannerState.error === 'object' && plannerState.error.details" class="mt-1 text-xs whitespace-pre-wrap bg-red-50 p-1 rounded">{{ plannerState.error.details }}</pre>
    </div>
  </div>
</template>

<style>
.prose {
  max-width: none;
}

.prose pre {
  background-color: #f8f9fa;
  padding: 1rem;
  border-radius: 0.5rem;
  margin: 1rem 0;
  overflow-x: auto;
  white-space: pre-wrap;
  word-wrap: break-word;
}

.prose code {
  background-color: #f3f4f6;
  padding: 0.2rem 0.4rem;
  border-radius: 0.25rem;
  white-space: pre-wrap;
  word-wrap: break-word;
}

.overflow-x-auto {
  max-width: 100%;
  scrollbar-width: thin;
  scrollbar-color: rgba(156, 163, 175, 0.5) transparent;
}

.overflow-x-auto::-webkit-scrollbar {
  height: 6px;
}

.overflow-x-auto::-webkit-scrollbar-track {
  background: transparent;
}

.overflow-x-auto::-webkit-scrollbar-thumb {
  background-color: rgba(156, 163, 175, 0.5);
  border-radius: 3px;
}

.whitespace-pre-wrap {
  white-space: pre-wrap;
}

.break-words {
  word-wrap: break-word;
}

.animated-thinking-indicator {
  position: relative;
  overflow: hidden;
  padding: 2px 4px;
  border-radius: 4px;
  white-space: nowrap;
}

.animated-thinking-indicator::after {
  content: '';
  position: absolute;
  top: 0;
  left: -100%;
  width: 100%;
  height: 100%;
  background: linear-gradient(
    90deg,
    transparent,
    rgba(209, 213, 219, 0.6),
    transparent
  );
  animation: sweep 1.8s linear infinite;
}

@keyframes sweep {
  0% {
    left: -100%;
  }
  50% {
    left: 100%;
  }
  100% {
     left: 100%;
  }
}

.h-8 {
  height: 2rem;
}

.accordion-enter-active,
.accordion-leave-active {
  transition: all 0.3s ease-out;
  max-height: 500px;
  overflow: hidden;
}

.accordion-enter-from,
.accordion-leave-to {
  opacity: 0;
  max-height: 0;
  padding-top: 0;
  padding-bottom: 0;
  margin-top: 0;
  margin-bottom: 0;
  border-top-width: 0;
  border-bottom-width: 0;
}

.accordion-enter-to,
.accordion-leave-from {
  opacity: 1;
  max-height: 500px;
}
</style> 