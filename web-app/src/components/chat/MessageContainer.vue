<script setup lang="ts">
import { computed } from 'vue';
import type { Message } from '@/composables/useChatState';
import { XCircleIcon } from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';
import { getMarkedContent } from '@/utils/markdown';
import MessageTimeline from './MessageTimeline.vue';
import StatusIndicator from './StatusIndicator.vue';

// --- Props ---
const props = defineProps<{
  message: Message;
  messageIndex: number;
  isLastMessage: boolean;
  prettyPrintFn: (data: any) => string;
  events: any[];
  isInitialLoading: boolean;
}>();

// REMOVED: emit - unused variable

// Show status indicator only for last assistant message
const showStatusIndicator = computed(() => props.isLastMessage && props.message.role === 'assistant');

const isMessageComplete = computed(() => {
  if (!props.events || props.events.length === 0) return false;
  // Message is complete if it has an END chunk
  return props.events.some(e => e.stage === 'end');
});
</script>

<template>
  <!-- EXACT message container extraction from ChatMessageDisplay.vue -->
  
  <!-- User Message -->
  <div v-if="message.role === 'user'" class="mb-6 px-6">
    <div class="flex justify-end">
      <div class="max-w-2xl bg-gray-100 rounded-2xl px-4 py-3">
        <p class="text-gray-900">{{ message.content || '' }}</p>
      </div>
    </div>
  </div>

  <!-- Assistant Message -->
  <div v-else-if="message.role === 'assistant'" class="mb-6 px-6">
    <div class="flex items-start space-x-4">
      <div class="w-8 h-8 bg-black rounded-full flex items-center justify-center flex-shrink-0">
        <SparklesIconSolid class="h-4 w-4 text-white" />
      </div>
      
      <div class="flex-1 space-y-4">
        <!-- Status Indicator -->
        <StatusIndicator 
          v-if="showStatusIndicator"
          :events="events"
          :isMessageComplete="isMessageComplete"
          :isInitialLoading="isInitialLoading"
        />
        
        <!-- Message Timeline - Timeline events or content -->
        <MessageTimeline
          :message="message"
          :prettyPrintFn="prettyPrintFn"
        />
        
        <!-- Fallback content display if no timeline events -->
        <div v-if="!message.unifiedEvents?.length && message.content" 
             class="prose prose-gray max-w-none" 
             v-html="getMarkedContent(message.content || '')">
        </div>
      </div>
    </div>
  </div>

  <!-- Error Message -->
  <div v-else-if="message.role === 'error'" class="mb-6 px-6">
    <div class="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3">
      <div class="flex items-center gap-2">
        <XCircleIcon class="h-4 w-4" />
        <span class="text-sm">{{ message.content || '' }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* EXACT prose styling preservation from ChatMessageDisplay.vue */
.prose {
  color: #374151;
  line-height: 1.625;
  max-width: none !important;
}

.prose :deep(h1) { 
  font-size: 1.25rem;
  font-weight: 600;
  color: #111827;
  margin-bottom: 0.75rem;
  margin-top: 0;
}

.prose :deep(h2) { 
  font-size: 1.125rem;
  font-weight: 600;
  color: #111827;
  margin-bottom: 0.5rem;
  margin-top: 1rem;
}

.prose :deep(h3) { 
  font-size: 1rem;
  font-weight: 600;
  color: #111827;
  margin-bottom: 0.5rem;
  margin-top: 0.75rem;
}

.prose :deep(p) { 
  margin-bottom: 0.75rem;
  line-height: 1.625;
  color: #374151;
}

.prose :deep(ul), .prose :deep(ol) { 
  margin-bottom: 1rem;
  padding-left: 1.25rem;
}

.prose :deep(li) { 
  margin-bottom: 0.25rem;
  line-height: 1.625;
}

.prose :deep(blockquote) { 
  border-left: 4px solid #d1d5db;
  padding-left: 1rem;
  font-style: italic;
  color: #374151;
  margin: 1rem 0;
}

.prose :deep(code:not(.hljs)) { 
  background-color: #f3f4f6;
  color: #374151;
  padding: 0.125rem 0.375rem;
  border-radius: 0.25rem;
  font-size: 0.875rem;
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
}

.prose :deep(pre.hljs) {
  background-color: #f9fafb;
  border: 1px solid #e5e7eb;
  color: #374151;
  padding: 1rem;
  border-radius: 0.75rem;
  margin: 1rem 0;
  font-size: 0.875rem;
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  overflow-x: auto;
  box-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px 0 rgba(0, 0, 0, 0.06);
}

.prose :deep(pre.hljs code) {
  background: transparent;
  color: inherit;
  padding: 0;
}

.prose :deep(a) { 
  color: #2563eb;
  transition: color 0.15s ease-in-out;
  text-decoration: underline;
}

.prose :deep(a:hover) { 
  color: #1d4ed8;
}

.prose :deep(strong) { 
  font-weight: 600;
  color: #111827;
}

.prose :deep(em) { 
  font-style: italic;
  color: #374151;
}

/* User message styling preservation */
.bg-gray-100 {
  background-color: #f3f4f6;
}
</style> 