<script setup lang="ts">
import { ref, computed, watch, nextTick } from 'vue';
import type { Message, DisplayToolResponse, GroupedToolResponse } from './composables/useChatState'; // Import shared types
import { ChevronDownIcon, ChevronRightIcon, ArrowPathIcon, XCircleIcon, CalculatorIcon, CloudIcon, SparklesIcon } from '@heroicons/vue/24/outline'; // Keep outline icons here
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid'; // Import solid version separately
import { marked } from 'marked'; // Needed for getMarkedContent
import hljs from 'highlight.js'; // Needed for getMarkedContent

// Import ToolDisplay component (will be created/populated later)
import ToolDisplay from './ToolDisplay.vue';

// --- Props ---
const props = defineProps<{
  messages: Message[];
  isLoading: boolean;
  activeToolCallInfo: { name: string; iconComponent: any | null } | null;
  expandedTools: { [key: string]: boolean };
  subAgentTimelines: Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>>;
  prettyPrintFn: (data: any) => string;
  hasFinalContentStarted: boolean; // Pass this down from the parent
}>();

// --- Emits ---
// Define emits for actions needed in the parent, e.g., toggling tool expansion
const emit = defineEmits<{
  (e: 'toggleToolExpansion', callId: string): void;
  (e: 'copyToClipboard', text: string): void;
  (e: 'retryToolCall', toolCall: DisplayToolResponse): void;
  // Add other emits later if needed (e.g., for retry buttons)
}>();

// --- Configure marked ONCE during setup ---
marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    code(code, language) {
      if (language && hljs.getLanguage(language)) {
        try {
          return `<pre><code class="hljs language-${language}">${hljs.highlight(code, { language }).value}</code></pre>`
        } catch { /* ignore */ }
      }
      try {
         return `<pre><code class="hljs">${hljs.highlightAuto(code).value}</code></pre>`
      } catch { /* ignore */ }
      return `<pre><code>${code}</code></pre>` // Fallback
    }
  }
});
// --- End marked configuration ---

// --- Local State & Logic for this component ---
const messageContainer = ref<HTMLDivElement | null>(null);
const autoScroll = ref(true); // Keep auto-scroll preference local

// Helper function moved from ChatInterface
// Consider moving to a shared utils or composable later
const getMarkedContent = (content: string): string => {
  try {
    // Explicitly cast the result to string
    const rawHtml = marked(content) as string;
    // SANITIZE if needed
    return rawHtml;
  } catch (e) {
    console.error('[ChatMessageDisplay] Error rendering markdown:', e);
    return `<p>Error rendering content.</p>`
  }
}

// Helper function moved from ChatInterface
// Consider moving to a shared utils or composable later
const splitRunningText = (toolName: string | null | undefined): string[] => {
  const text = `Running ${toolName || ''}...`;
  return text.split('');
};

// Scroll logic moved from ChatInterface
const scrollToBottom = async () => {
  if (!autoScroll.value || !messageContainer.value) return;
  await nextTick();
  if (messageContainer.value) {
      messageContainer.value.scrollTop = messageContainer.value.scrollHeight;
  }
};

// Watch for new messages to trigger scroll
watch(() => props.messages.length, async () => {
  await scrollToBottom();
}, { flush: 'post' }); // Use flush: 'post' to wait for DOM updates

// Also watch for changes within the last message (streaming content)
watch(() => props.messages[props.messages.length - 1]?.content, async () => {
    await scrollToBottom();
}, { flush: 'post' });

// Watch for tool responses appearing/changing in the last message
watch(() => props.messages[props.messages.length - 1]?.toolResponses?.length, async () => {
    await scrollToBottom();
}, { flush: 'post' });

// Watch for planDetails appearing or changing status in the last message
watch(() => props.messages[props.messages.length - 1]?.planDetails?.status, async (newStatus, oldStatus) => {
    if (newStatus && newStatus !== 'pending') { // Scroll when plan is completed or errored
        await scrollToBottom();
    }
}, { flush: 'post', deep: true });

// Lifecycle hook if initial scroll is needed (e.g., on page load/reload)
// onMounted(scrollToBottom); // Optional: Depends if initial scroll is desired

// <<< Computed property to check if a message *has content or tools* >>>
// Renaming slightly for clarity, but logic is the same
const messageHasRenderableContent = (message: Message): boolean => {
  const hasContent = message.content && message.content.trim() !== '';
  const hasTools = !!(message.groupedToolResponses && message.groupedToolResponses.length > 0);
  return hasContent || hasTools;
};

</script>

<template>
  <div ref="messageContainer" class="flex-1 overflow-y-auto p-4 space-y-4">
    <!-- Removed Indicator from here -->

    <template v-for="(message, messageIndex) in messages" :key="message.id">
      <!-- User Message -->
      <div v-if="message.role === 'user'" class="flex justify-end">
        <div class="bg-blue-600 text-white rounded-lg px-4 py-2 max-w-3xl">
          {{ message.content }}
        </div>
      </div>

      <!-- Error Message -->
      <div v-else-if="message.role === 'error'" class="flex justify-center">
        <div class="bg-red-100 text-red-700 rounded-lg px-4 py-2">
          {{ message.content }}
        </div>
      </div>

      <!-- Assistant Message Slot -->
      <div v-else-if="message.role === 'assistant'" class="flex flex-col space-y-2">

         <!-- 1. Display Indicator (if applicable) -->
         <div v-if="messageIndex === messages.length - 1 && activeToolCallInfo"
              class="flex items-center justify-start pl-0 p-2 text-sm text-gray-500 h-8 bg-white">
              <div class="flex items-center space-x-1.5">
                  <!-- Icon Rendering -->
                  <component
                    v-if="activeToolCallInfo.iconComponent"
                    :is="activeToolCallInfo.iconComponent"
                    :class="['h-5 w-5', activeToolCallInfo.name && activeToolCallInfo.name.toLowerCase().includes('planning') ? 'text-purple-500 animate-pulse' : activeToolCallInfo.name && activeToolCallInfo.name.toLowerCase().includes('thinking') ? 'text-blue-500 animate-pulse' : 'text-gray-400']"
                    aria-hidden="true"
                  />
                  <!-- Text -->
                  <span class="character-highlight-text">
                      <span v-for="(char, index) in activeToolCallInfo.name.split('')" :key="index" :style="{ animationDelay: `${index * 0.08}s` }">
                          {{ char === ' ' ? '&nbsp;' : char }}
                      </span>
                  </span>
               </div>
         </div>

         <!-- 2. Display Planner Output -->
         <div v-if="message.planDetails" 
              class="my-1 p-0">
            <div class="bg-gray-50 rounded-lg shadow-sm border border-gray-200">
                <button @click="message.planDetails && (message.planDetails.isExpanded = !message.planDetails.isExpanded)" class="flex items-center justify-between w-full text-left px-3 py-2 text-sm font-medium text-gray-700 hover:bg-gray-100 focus:outline-none rounded-t-lg">
                <span class="flex items-center">
                    <SparklesIconSolid class="h-4 w-4 inline-block mr-2 text-purple-600" />
                    Agent Plan {{ message.planDetails.status === 'error' ? '(Error Finalizing Plan)' : '' }}
                </span>
                <ChevronDownIcon v-if="message.planDetails" :class="{'transform rotate-180': message.planDetails.isExpanded, 'h-5 w-5 text-gray-500 transition-transform duration-200': true}" />
                </button>
                <div v-if="message.planDetails && message.planDetails.isExpanded" class="px-3 pb-2 pt-1 border-t border-gray-200">
                    <div v-if="message.planDetails.error" class="mt-2 text-red-600 prose prose-sm max-w-none">
                        <p><strong>Planner Error:</strong> {{ typeof message.planDetails.error === 'string' ? message.planDetails.error : message.planDetails.error.message }}</p>
                        <pre v-if="typeof message.planDetails.error === 'object' && message.planDetails.error.details" class="mt-1 text-xs whitespace-pre-wrap bg-red-50 p-1 rounded">{{ prettyPrintFn(message.planDetails.error.details) }}</pre>
                    </div>
                    <pre v-else-if="message.planDetails.text && message.planDetails.text.trim() !== ''" class="mt-2 text-xs whitespace-pre-wrap bg-white p-2 rounded border border-gray-200 max-h-60 overflow-y-auto">{{ message.planDetails.text }}</pre>
                    <p v-else-if="!message.planDetails.error" class="mt-2 text-xs text-gray-500"><em>The planner ran but did not produce specific steps for this phase.</em></p>
                </div>
            </div>
         </div>

         <!-- 3. Assistant Text Content (Now after plan) -->
         <!-- Only render this div if there's actual content OR if there's no plan and no tools (to avoid empty assistant bubbles) -->
         <div v-if="message.content && message.content.trim() !== ''" 
              class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
              <div v-html="getMarkedContent(message.content)" class="prose prose-sm"></div>
         </div>

         <!-- 4. Tool Display Area (Now after plan and content) -->
         <ToolDisplay
              v-if="message.groupedToolResponses && message.groupedToolResponses.length > 0"
              :grouped-tool-responses="message.groupedToolResponses"
              :expanded-tools="props.expandedTools"
              :sub-agent-timelines="props.subAgentTimelines"
              :pretty-print-fn="props.prettyPrintFn"
              @toggle-tool-expansion="(groupId) => emit('toggleToolExpansion', groupId)"
              @copy-to-clipboard="(text) => emit('copyToClipboard', text)"
              @retry-tool-call="(toolCall) => emit('retryToolCall', toolCall)"
            />
            
         <!-- Fallback for an assistant message that has no plan, no content, and no tools -->
         <!-- This can happen if the stream ends prematurely or if an error occurs before any output -->
         <div v-if="!message.planDetails && (!message.content || message.content.trim() === '') && (!message.groupedToolResponses || message.groupedToolResponses.length === 0) && messageIndex === messages.length - 1 && !isLoading && !activeToolCallInfo"
              class="text-sm text-gray-500 italic ml-0 md:ml-8">
           Assistant is finalizing...
         </div>

      </div>
    </template>
  </div>
</template>

<style scoped>
/* Add component-specific styles here if needed */
/* Keep the prose styles global or move them here if only needed here */
.prose {
  max-width: none;
}
.prose pre {
  background-color: #f8f9fa; /* Example */
  /* ... other pre styles ... */
}
.prose code {
  background-color: #f3f4f6; /* Example */
  /* ... other code styles ... */
}

/* Keep character highlight styles if used */
.character-highlight-text {
  display: inline-block; /* Ensure spans flow correctly */
  white-space: pre; /* Preserve spaces */
}

.character-highlight-text span {
  display: inline-block; /* Needed for animation */
  /* Start dimmer for more pronounced effect */
  opacity: 0.4;
  /* Apply the modified animation */
  animation: characterFadeEnhanced 1.3s infinite alternate; /* Slightly faster */
  animation-fill-mode: both; /* Keep state at end of animation */
}

/* Modified Keyframes for more pronounced effect */
@keyframes characterFadeEnhanced {
  0%, 100% { /* Hold at start/end */
    opacity: 0.4; /* Dimmer start/end */
  }
  50% { /* Highlight state */
    opacity: 1; /* Fully opaque */
  }
}

.h-8 {
    height: 2rem;
}
</style>
