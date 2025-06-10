<script setup lang="ts">
import { onMounted, onUnmounted, computed, nextTick } from 'vue'
import { debounce, DebouncedFunc } from 'lodash-es'
import { useChatState, type IndicatorState, type Message } from './composables/useChatState'
import { useToolStateAndLogic } from './composables/useToolStateandLogic'
import { useChatApiAndStream } from './composables/useChatApiAndStream'
import ChatInput from './ChatInput.vue'
import ChatMessageDisplay from './ChatMessageDisplay.vue'

const {
  messages,
  newMessage,
  isLoading,
  isRetrying,
  thinkingState,
  plannerState,
  reflectionState,
  indicatorState
} = useChatState()

const suggestions = [
  "What tools are available?",
  "Add two numbers using calculator", 
  "Help me understand your capabilities",
  "Show me some examples"
]

// Helper to generate unique IDs (if not available from useChatState)
const generateMsgId = () => `msg_${Date.now()}_${Math.random().toString(36).substring(2, 7)}`;

const {
  expandedTools,
  subAgentTimelines,
  updateSubAgentContent,
  updateToolResponse,
  updateToolProgress,
  addToolCallPlaceholder,
  toggleToolResult,
  clearToolState
} = useToolStateAndLogic()

const {
  hasFinalContentStarted,
  sendMessage,
  retryToolCall,
  prettyPrint,
  clearPendingIndicator,
  setIndicator
} = useChatApiAndStream({
  messages,
  isLoading,
  isRetrying,
  subAgentTimelines,
  addToolCallPlaceholder,
  updateToolResponse,
  updateSubAgentContent,
  updateToolProgress,
  clearToolState,
  thinkingState,
  plannerState,
  reflectionState,
  indicatorState
})

const activeToolCallInfoForDisplay = computed(() => {
  if (indicatorState.name && indicatorState.activity) {
    const result = {
      name: indicatorState.name,
      iconComponent: indicatorState.iconComponent
    };
    return result;
  }
  return null;
});

// This function will handle the actual submission logic
const handleActualSubmit = async () => {
  const currentMessageContent = newMessage.value.trim();
  if (!currentMessageContent) return;

  console.log('🚀 handleActualSubmit called');

  // Step 1: Create user message
  const userMessage: Message = {
    id: generateMsgId(),
    role: 'user',
    content: currentMessageContent,
    timestamp: Date.now()
  };

  // Step 2: Create assistant message placeholder
  const assistantPlaceholder: Message = {
    id: generateMsgId(),
    role: 'assistant',
    content: '',
    toolResponses: [],
    timestamp: Date.now(),
  };

  // Step 3: Add both to messages array (user first, assistant second)
  messages.value.push(userMessage, assistantPlaceholder);
  console.log('📝 Added user message:', userMessage.id, 'and assistant placeholder:', assistantPlaceholder.id);

  // Step 4: Set initial thinking indicator & loading state
  setIndicator('Thinking...', 'thinking_start');
  isLoading.value = true; 
  console.log('🧠 Indicator state after setIndicator:', indicatorState);
  console.log('⏳ isLoading set to:', isLoading.value);
  
  // Ensure DOM updates and prop changes are processed before calling sendMessage
  await nextTick();
  console.log('⏭️ nextTick has completed');

  const messageToSendToApi = userMessage.content; // Use content from created userMessage
  newMessage.value = ''; 

  // Step 5: Initiate API call
  await sendMessage(messageToSendToApi, assistantPlaceholder.id);
};

let debouncedSubmit: DebouncedFunc<() => Promise<void>> | null = null
const DEBOUNCE_MS = 0

onMounted(() => {
  debouncedSubmit = debounce(handleActualSubmit, DEBOUNCE_MS, { leading: true, trailing: false })
})

onUnmounted(() => {
  if (debouncedSubmit) {
    debouncedSubmit.cancel()
  }
  clearPendingIndicator()
})
</script>

<template>
  <!-- ChatGPT-inspired layout with generous spacing -->
  <div class="flex flex-col h-full bg-white">
    <!-- Messages area with ChatGPT's max-width and centering -->
    <div class="flex-1 overflow-auto">
      <div class="max-w-4xl mx-auto">
        <ChatMessageDisplay
          :messages="messages"
          :is-loading="isLoading"
          :active-tool-call-info="activeToolCallInfoForDisplay"
          :expanded-tools="expandedTools"
          :sub-agent-timelines="subAgentTimelines"
          :has-final-content-started="hasFinalContentStarted"
          :thinking-state="thinkingState"
          :planner-state="plannerState"
          :reflection-state="reflectionState"
          :suggestions="suggestions"
          @toggle-tool-expansion="toggleToolResult"
          @retry-tool-call="retryToolCall"
          @suggestion-click="newMessage = $event; debouncedSubmit?.()"
          :pretty-print-fn="prettyPrint"
        />
      </div>
    </div>

    <!-- Input area -->
    <ChatInput
      v-model:newMessage="newMessage"
      :is-loading="isLoading"
      @submit-message="debouncedSubmit?.()"
    />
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