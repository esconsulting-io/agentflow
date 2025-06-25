<script setup lang="ts">
import { computed, watchEffect } from 'vue';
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

// Check if we have timeline events (for showing in expandable StatusIndicator)
const hasTimelineEvents = computed(() => {
  return props.events && props.events.length > 0;
});

// Show status indicator for all assistant messages that have timeline events
const showStatusIndicator = computed(() => 
  props.message.role === 'assistant' && hasTimelineEvents.value
);

const isMessageComplete = computed(() => {
  if (!props.events || props.events.length === 0) return false;
  // Message is complete if it has an END chunk
  return props.events.some(e => e.stage === 'end');
});

// Extract final response content for display
const finalResponseContent = computed(() => {
  // Final response is now accumulated directly in message.content
  // (final response chunks are excluded from timeline events)
  return props.message.content || '';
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
        <!-- Status Indicator with Timeline Content -->
        <StatusIndicator 
          v-if="showStatusIndicator"
          :events="events"
          :isMessageComplete="isMessageComplete"
          :isInitialLoading="isInitialLoading"
        >
          <template #timeline-content>
            <!-- Timeline content goes inside the expandable StatusIndicator -->
            <MessageTimeline
              v-if="hasTimelineEvents"
              :events="events"
              :prettyPrintFn="prettyPrintFn"
            />
          </template>
        </StatusIndicator>
        
        <!-- Final Response Content -->
        <div 
          v-if="finalResponseContent" 
          class="prose prose-gray max-w-none final-response" 
          v-html="getMarkedContent(finalResponseContent)"
        >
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

/* Enhanced styling for final response text */
.final-response {
  margin-top: var(--space-6); /* Add spacing above final response */
}

/* Override all paragraph styling to match user messages */
.final-response :deep(p),
.prose.final-response :deep(p) {
  font-size: 1rem !important; /* Match user message font size */
  line-height: 1.5 !important; /* Match user message line height */
  color: #111827 !important; /* Match user message color (text-gray-900) */
  font-weight: 400 !important; /* Match user message font weight */
  margin-bottom: 0.75rem !important;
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

/* Base prose paragraph styling - fallback */
.prose :deep(p) { 
  margin-bottom: 0.75rem;
  line-height: 1.5 !important; /* Updated to match user message */
  color: #111827 !important; /* Updated to match user message (text-gray-900) */
  font-size: 1rem !important; /* Updated to match user message */
  font-weight: 400 !important; /* Updated to match user message */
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
  background-color: var(--code-bg-inline);
  color: var(--code-text);
  padding: 0.125rem 0.375rem;
  border-radius: var(--code-radius);
  font-size: var(--code-font-size);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
}

.prose :deep(pre.hljs) {
  background-color: var(--code-bg);
  border: 1px solid var(--code-border);
  color: var(--code-text);
  padding: var(--code-padding);
  border-radius: var(--code-radius);
  margin: 1rem 0;
  font-size: var(--code-font-size);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  line-height: var(--code-line-height);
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
  background-color: var(--bg-secondary);
}
</style> 