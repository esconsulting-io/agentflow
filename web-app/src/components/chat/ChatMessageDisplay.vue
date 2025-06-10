<script setup lang="ts">
import { ref, watch, nextTick, onUnmounted, computed } from 'vue';
import type { Message, DisplayToolResponse, GroupedToolResponse, DisplayableTimelineEvent, StreamingStageData } from './composables/useChatState';
import { ChevronDownIcon, ChevronRightIcon, ArrowPathIcon, XCircleIcon, SparklesIcon } from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';
import { marked } from 'marked';
import hljs from 'highlight.js';
import { 
  LightBulbIcon, 
  DocumentTextIcon, 
  AdjustmentsHorizontalIcon,
  CheckCircleIcon,
  MagnifyingGlassIcon,
  ExclamationTriangleIcon,
  WrenchScrewdriverIcon
} from '@heroicons/vue/24/outline';

import ToolDisplay from './ToolDisplay.vue';
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import type { PlanResult, ThinkingResult, ReflectionResult, TimelineEvent } from './composables/useToolStateandLogic';
import { getStageIcon } from '@/utils/stageRegistry';

// --- Props ---
const props = defineProps<{
  messages: Message[];
  isLoading: boolean;
  activeToolCallInfo: { name: string; } | null;
  expandedTools: { [key: string]: boolean };
  subAgentTimelines: Record<string, {
    events: Array<TimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>;
  prettyPrintFn: (data: any) => string;
  plannerState?: {
    isPlanning: boolean;
    accumulatedPlanText?: string;
    error?: string | { message: string; type?: string; details?: any; } | null;
  };
  thinkingState?: {
    isActive: boolean;
    accumulatedText?: string;
    error?: string | null;
  };
  reflectionState?: {
    isReflecting: boolean;
    accumulatedCritiqueText?: string;
    accumulatedRefinementText?: string;
    error?: string | { message: string; type?: string; details?: any; } | null;
  };
  suggestions: string[];
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'suggestion-click', suggestion: string): void;
  (e: 'toggleToolExpansion', groupId: string): void;
  (e: 'retryToolCall', toolResponse: DisplayToolResponse): void;
}>();

// --- Configure marked ONCE during setup ---
marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    code(code, language) {
      const validLanguage = language && hljs.getLanguage(language);
      const highlightedCode = validLanguage
        ? hljs.highlight(code, { language, ignoreIllegals: true }).value
        : hljs.highlightAuto(code).value;
      return `<pre class="hljs custom-scrollbar"><code class="language-${validLanguage ? language : 'plaintext'}">${highlightedCode}</code></pre>`;
    }
  }
});

// --- Local State & Logic for this component ---
const messageContainer = ref<HTMLDivElement | null>(null);
const autoScroll = ref(true);

const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[ChatMessageDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};

const scrollToBottom = async () => {
  if (!autoScroll.value || !messageContainer.value) return;
  await nextTick();
  if (messageContainer.value) {
      messageContainer.value.scrollTop = messageContainer.value.scrollHeight;
  }
};

watch(() => props.messages.length, () => scrollToBottom(), { flush: 'post' });
watch(() => props.messages[props.messages.length - 1]?.content, () => scrollToBottom(), { flush: 'post' });

// Expandable sections state (for planning, thinking, reflection summaries within a message)
const expandedItems = ref<{ [key: string]: boolean }>({});
const toggleExpansionForKey = (key: string) => {
  expandedItems.value[key] = !expandedItems.value[key];
};

// Minimal status tracking logic for the last message indicator
const lastMessageStatusContext = computed(() => {
  if (props.activeToolCallInfo?.name) {
    const indicatorName = props.activeToolCallInfo.name;
    let type = 'tool';
    if (indicatorName.includes('Thinking')) type = 'thinking';
    else if (indicatorName.includes('Planning')) type = 'planning';
    else if (indicatorName.includes('Reflecting')) type = 'reflection';
    else if (indicatorName.includes('Thought for a few seconds')) type = 'default';
    return { text: indicatorName.endsWith('...') ? indicatorName : `${indicatorName}...`, type };
  }
  if (props.thinkingState?.isActive) return { text: "Thinking...", type: 'thinking' };
  if (props.plannerState?.isPlanning) return { text: "Planning...", type: 'planning' };
  if (props.reflectionState?.isReflecting) return { text: "Reflecting...", type: 'reflection' };
  if (props.isLoading) return { text: "Processing...", type: 'processing' };
  return { text: "", type: 'empty' }; // Default empty state if nothing is active
});

// UNIFIED STATUS ICON SYSTEM - Replaces hardcoded switch statement
const { getStageDisplayConfig } = useUniversalDisplay();

const getStatusIcon = (iconType: string) => {
  if (iconType === 'default' || iconType === 'empty') return null;
  
  const config = getStageDisplayConfig({
    stageType: iconType,
    status: iconType === 'thinking' || iconType === 'planning' || iconType === 'reflection' ? 'running' : 'completed'
  });
  return config.iconComponent;
};

// --- Strongly-typed helpers for unified DisplayableTimelineEvent structure ---
type ToolBlockData = { groupedToolResponses: GroupedToolResponse[] };
const asContent = (e: DisplayableTimelineEvent) => e.data as { text: string };
const asTool    = (e: DisplayableTimelineEvent) => e.data as ToolBlockData;

// Unified stage data helpers that work with StreamingStageData
const getStageData = (e: DisplayableTimelineEvent) => e.data as StreamingStageData;
const getStageResult = (e: DisplayableTimelineEvent) => {
  const stageData = getStageData(e);
  return stageData.finalResult || null;
};
const getStageContent = (e: DisplayableTimelineEvent) => {
  const stageData = getStageData(e);
  return stageData.streamingContent || '';
};
const isStageStreaming = (e: DisplayableTimelineEvent) => {
  const stageData = getStageData(e);
  return stageData.isStreaming || false;
};
const hasStageError = (e: DisplayableTimelineEvent) => {
  const stageData = getStageData(e);
  return stageData.isError || false;
};
const getStageError = (e: DisplayableTimelineEvent) => {
  const stageData = getStageData(e);
  return stageData.error || null;
};

// Type-safe result getters for specific stage types
const getPlanningResult = (e: DisplayableTimelineEvent) => getStageResult(e) as PlanResult | null;
const getThinkingResult = (e: DisplayableTimelineEvent) => getStageResult(e) as ThinkingResult | null;
const getReflectionResult = (e: DisplayableTimelineEvent) => getStageResult(e) as ReflectionResult | null;

// Use the timelines passed down from ChatInterface (single source of truth)
const liveSubAgentTimelines = computed(() => props.subAgentTimelines);

</script>

<template>
  <div ref="messageContainer" class="flex-1 overflow-y-auto">
    <div v-if="messages.length === 0" class="flex items-center justify-center min-h-[60vh] px-6">
      <div class="text-center max-w-md">
        <div class="w-12 h-12 mx-auto mb-8 bg-black rounded-full flex items-center justify-center">
          <SparklesIconSolid class="h-6 w-6 text-white" />
        </div>
        <h1 class="text-2xl font-normal text-gray-900 mb-8">How can I help you today?</h1>
        <div class="flex flex-wrap gap-2 justify-center">
          <button 
            v-for="suggestionItem in suggestions" 
            :key="suggestionItem"
            @click="$emit('suggestion-click', suggestionItem)"
            class="px-4 py-2 bg-gray-100 hover:bg-gray-200 rounded-2xl text-sm text-gray-700 transition-colors"
          >
            {{ suggestionItem }}
          </button>
        </div>
      </div>
    </div>
    
    <div v-else class="py-8">
      <template v-for="(message, messageIndex) in messages" :key="message.id">
        
        <div v-if="message.role === 'user'" class="mb-6 px-6">
          <div class="flex justify-end">
            <div class="max-w-2xl bg-gray-100 rounded-2xl px-4 py-3">
              <p class="text-gray-900">{{ message.content || '' }}</p>
            </div>
          </div>
        </div>

        <div v-else-if="message.role === 'assistant'" class="mb-6 px-6">
          <div class="flex items-start space-x-4">
            <div class="w-8 h-8 bg-black rounded-full flex items-center justify-center flex-shrink-0">
              <SparklesIconSolid class="h-4 w-4 text-white" />
            </div>
            
            <div class="flex-1 space-y-4">
              <div v-if="messageIndex === messages.length - 1 && lastMessageStatusContext.text" class="h-8 mb-3">
                <div class="flex items-center h-full">
                  <div class="flex items-center space-x-2">
                    <component 
                      :is="getStatusIcon(lastMessageStatusContext.type)" 
                      v-if="getStatusIcon(lastMessageStatusContext.type)" 
                      class="h-4 w-4 text-gray-500 flex-shrink-0" 
                      aria-hidden="true" 
                    />
                    <div 
                      :class="{ 'status-text-animated': ['thinking','planning','tool','reflection','processing'].includes(lastMessageStatusContext.type) }"
                      :data-text="lastMessageStatusContext.text"
                    >
                      {{ lastMessageStatusContext.text.endsWith('...') ? lastMessageStatusContext.text.slice(0, -3) : lastMessageStatusContext.text }}
                    </div>
                  </div>
                </div>
              </div>
              
              <template v-if="message.displayableEvents && message.displayableEvents.length > 0">
                <template v-for="eventItem in message.displayableEvents.slice().sort((a,b) => a.timestamp - b.timestamp)" :key="eventItem.id">
                  
                  <div v-if="eventItem.type === 'content_segment'" 
                       class="prose prose-gray max-w-none"
                       v-html="getMarkedContent(asContent(eventItem).text)">
                  </div>

                  <div v-else-if="eventItem.type === 'planning_summary' && eventItem.data" class="mb-4">
                    <button @click="toggleExpansionForKey(eventItem.id)" class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left">
                      <component :is="expandedItems[eventItem.id] ? ChevronDownIcon : ChevronRightIcon" class="h-3 w-3 mr-1" />
                      <span>Generated a plan</span>
                    </button>
                    <div v-if="expandedItems[eventItem.id]" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                      <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                        <component :is="getStageIcon('planning_content')" class="h-3 w-3 text-gray-400" />
                        <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Planning</span>
                      </div>
                      <div class="planning-content text-sm text-gray-800 prose prose-sm break-words">
                        <!-- Show streaming content if actively streaming -->
                        <div v-if="isStageStreaming(eventItem) && getStageContent(eventItem)" 
                             v-html="getMarkedContent(getStageContent(eventItem))" class="mb-2"></div>
                        
                        <!-- Show final result if completed -->
                        <template v-else-if="getPlanningResult(eventItem)">
                          <div v-if="getPlanningResult(eventItem)?.thoughts" v-html="getMarkedContent(getPlanningResult(eventItem)!.thoughts)" class="mb-2"></div>
                          <ul v-if="getPlanningResult(eventItem)?.plan_steps && getPlanningResult(eventItem)!.plan_steps.length > 0" class="list-decimal pl-5 space-y-1">
                            <li v-for="(step, index) in getPlanningResult(eventItem)!.plan_steps" :key="index" v-html="getMarkedContent(typeof step === 'string' ? step : (step as any).description || String(step))"></li>
                          </ul>
                        </template>
                        
                        <!-- Show error if present -->
                        <div v-if="hasStageError(eventItem)" class="text-red-500 text-xs">Error: {{ getStageError(eventItem) }}</div>
                      </div>
                    </div>
                  </div>

                  <div v-else-if="eventItem.type === 'thinking_summary' && eventItem.data" class="mb-4">
                     <button @click="toggleExpansionForKey(eventItem.id)" class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left">
                      <component :is="expandedItems[eventItem.id] ? ChevronDownIcon : ChevronRightIcon" class="h-3 w-3 mr-1" />
                      <span>Internal Reasoning</span>
                    </button>
                    <div v-if="expandedItems[eventItem.id]" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                       <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                        <component :is="getStageIcon('reasoning_chunk')" class="h-3 w-3 text-gray-400" />
                        <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reasoning</span>
                      </div>
                      <div class="thinking-content prose prose-sm text-gray-700">
                        <!-- Show streaming content if actively streaming -->
                        <div v-if="isStageStreaming(eventItem) && getStageContent(eventItem)" 
                             v-html="getMarkedContent(getStageContent(eventItem))"></div>
                        
                        <!-- Show final result if completed -->
                        <div v-else-if="getThinkingResult(eventItem)?.thoughts" 
                             v-html="getMarkedContent(getThinkingResult(eventItem)!.thoughts)"></div>
                        
                        <!-- Show error if present -->
                        <div v-if="hasStageError(eventItem)" class="text-red-500 text-xs">Error: {{ getStageError(eventItem) }}</div>
                      </div>
                    </div>
                  </div>

                  <div v-else-if="eventItem.type === 'reflection_summary' && eventItem.data" class="mb-4">
                    <button @click="toggleExpansionForKey(eventItem.id)" class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left">
                      <component :is="expandedItems[eventItem.id] ? ChevronDownIcon : ChevronRightIcon" class="h-3 w-3 mr-1" />
                      <span>Reflection</span>
                    </button>
                    <div v-if="expandedItems[eventItem.id]" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                      <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                        <component :is="getStageIcon('reflection_content')" class="h-3 w-3 text-gray-400" />
                        <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reflection</span>
                      </div>
                      <div class="reflection-content prose prose-sm">
                        <!-- Show streaming content if actively streaming -->
                        <div v-if="isStageStreaming(eventItem) && getStageContent(eventItem)" 
                             v-html="getMarkedContent(getStageContent(eventItem))" class="mb-2"></div>
                        
                        <!-- Show final result if completed -->
                        <template v-else-if="getReflectionResult(eventItem)">
                          <div v-if="getReflectionResult(eventItem)!.is_adequate === false && getReflectionResult(eventItem)!.refined_response" 
                               class="mb-2 p-2 bg-yellow-50 border border-yellow-200 rounded-md flex items-center text-yellow-700 text-xs">
                             <ExclamationTriangleIcon class="h-4 w-4 mr-2 flex-shrink-0" />
                             <span class="font-medium">Response was refined.</span>
                          </div>
                          <div class="mb-2 flex items-center text-xs font-medium">
                            <CheckCircleIcon v-if="getReflectionResult(eventItem)!.is_adequate" class="h-4 w-4 mr-1.5 text-green-500 flex-shrink-0" />
                            <XCircleIcon v-else class="h-4 w-4 mr-1.5 text-red-500 flex-shrink-0" />
                            <span class="text-gray-700">
                              {{ getReflectionResult(eventItem)!.is_adequate ? 'Response deemed adequate' : 'Response deemed inadequate' }}
                            </span>
                          </div>
                          <div v-if="getReflectionResult(eventItem)!.critique" class="mb-2">
                            <strong class="text-xs text-gray-600">Critique:</strong>
                            <div class="text-gray-700" v-html="getMarkedContent(getReflectionResult(eventItem)!.critique!)"></div>
                          </div>
                        </template>
                        
                        <!-- Show error if present -->
                        <div v-if="hasStageError(eventItem)" class="text-red-500 text-xs">Error: {{ getStageError(eventItem) }}</div>
                      </div>
                    </div>
                  </div>

                  <div v-else-if="eventItem.type === 'tool_call_block' && eventItem.data" class="mb-4">
                    <ToolDisplay
                      :expanded-tools="props.expandedTools" 
                      :sub-agent-timelines="messageIndex === messages.length - 1 ? liveSubAgentTimelines : message.subAgentTimelines" 
                      @toggle-tool-expansion="$emit('toggleToolExpansion', $event)" 
                      @retry-tool-call="$emit('retryToolCall', $event)" 
                      :pretty-print-fn="props.prettyPrintFn"
                      :grouped-tool-responses="asTool(eventItem).groupedToolResponses"
                    />
                  </div>
                </template>
              </template>
              <div v-else-if="message.content" class="prose prose-gray max-w-none" v-html="getMarkedContent(message.content || '')">
              </div>
            </div>
          </div>
        </div>

        <div v-else-if="message.role === 'error'" class="mb-6 px-6">
          <div class="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3">
            <div class="flex items-center gap-2">
              <XCircleIcon class="h-4 w-4" />
              <span class="text-sm">{{ message.content || '' }}</span>
            </div>
          </div>
        </div>
      </template>
    </div>
    <div v-if="(isLoading || (lastMessageStatusContext.text !== '' && lastMessageStatusContext.type !== 'empty')) && !messages.some(m => m.role === 'assistant')" class="px-6 mb-6">
      <div class="flex items-start space-x-4">
        <div class="w-8 h-8 bg-black rounded-full flex items-center justify-center flex-shrink-0">
          <SparklesIconSolid class="h-4 w-4 text-white" />
        </div>
        <div class="flex-1">
          <div class="flex items-center space-x-3">
            <div 
              :class="{ 'status-text-animated': ['thinking','planning','tool','reflection','processing'].includes(lastMessageStatusContext.type) }"
              :data-text="lastMessageStatusContext.text || 'Processing...'"
            >
              {{ (lastMessageStatusContext.text || "Processing...").endsWith('...') ? (lastMessageStatusContext.text || "Processing...").slice(0, -3) : (lastMessageStatusContext.text || "Processing...") }}
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* === MODERN UI STYLES === */

/* Smooth animations and transitions */
.smooth-expand-enter-active,
.smooth-expand-leave-active {
  transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
  max-height: 2000px;
  overflow: hidden;
}

.smooth-expand-enter-from,
.smooth-expand-leave-to {
  opacity: 0;
  max-height: 0;
  padding-top: 0;
  padding-bottom: 0;
  margin-top: 0;
  margin-bottom: 0;
}

/* Custom scrollbar styling */
.custom-scrollbar::-webkit-scrollbar { 
  width: 6px; 
  height: 6px; 
}
.custom-scrollbar::-webkit-scrollbar-track { 
  @apply bg-transparent rounded-full; 
}
.custom-scrollbar::-webkit-scrollbar-thumb { 
  @apply bg-gray-300/70 rounded-full hover:bg-gray-400/70; 
}
.custom-scrollbar::-webkit-scrollbar-corner {
  @apply bg-transparent;
}

/* Enhanced fade animations */
@keyframes fade-in {
  from {
    opacity: 0;
    transform: translateY(20px) scale(0.98);
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
  }
}

@keyframes pulse-slow {
  0%, 100% {
    opacity: 0.3;
    transform: scale(1);
  }
  50% {
    opacity: 0.8;
    transform: scale(1.05);
  }
}

@keyframes pulse-subtle {
  0%, 100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.9;
    transform: scale(1.02);
  }
}

/* New checkmark appear animation */
@keyframes check-appear {
  0% {
    opacity: 0;
    transform: scale(0.8) rotate(-45deg);
  }
  50% {
    opacity: 1;
    transform: scale(1.1) rotate(0deg);
  }
  100% {
    opacity: 1;
    transform: scale(1) rotate(0deg);
  }
}

/* Avatar glow animation */
@keyframes avatar-glow {
  0%, 100% {
    opacity: 0.6;
    transform: scale(1);
  }
  50% {
    opacity: 0.8;
    transform: scale(1.1);
  }
}

/* Floating animation for environmental elements */
@keyframes float {
  0%, 100% {
    transform: translateY(0px) rotate(0deg);
    opacity: 0.4;
  }
  50% {
    transform: translateY(-10px) rotate(1deg);
    opacity: 0.6;
  }
}

.animate-fade-in {
  animation: fade-in 0.8s cubic-bezier(0.4, 0, 0.2, 1);
}

.animate-pulse-slow {
  animation: pulse-slow 4s ease-in-out infinite;
}

.animate-pulse-subtle {
  animation: pulse-subtle 2s ease-in-out infinite;
}

.animate-check-appear {
  animation: check-appear 0.6s cubic-bezier(0.34, 1.56, 0.64, 1);
}

.animate-avatar-glow {
  animation: avatar-glow 3s ease-in-out infinite;
}

.animate-float {
  animation: float 6s ease-in-out infinite;
}

.animation-delay-200 {
  animation-delay: 200ms;
  animation-fill-mode: both;
}

.animation-delay-400 {
  animation-delay: 400ms;
  animation-fill-mode: both;
}

.animation-delay-600 {
  animation-delay: 600ms;
  animation-fill-mode: both;
}

/* Enhanced prose styling for markdown content */
.prose {
  @apply text-gray-800 leading-relaxed;
  max-width: none !important;
}

.prose :deep(h1) { 
  @apply text-xl font-semibold text-gray-900 mb-3 mt-0;
}

.prose :deep(h2) { 
  @apply text-lg font-semibold text-gray-900 mb-2 mt-4;
}

.prose :deep(h3) { 
  @apply text-base font-semibold text-gray-900 mb-2 mt-3;
}

.prose :deep(p) { 
  @apply mb-3 leading-relaxed text-gray-800;
}

.prose :deep(ul), .prose :deep(ol) { 
  @apply mb-4 pl-5;
}

.prose :deep(li) { 
  @apply mb-1 leading-relaxed;
}

.prose :deep(blockquote) { 
  @apply border-l-4 border-gray-300 pl-4 italic text-gray-700 my-4;
}

.prose :deep(code:not(.hljs)) { 
  @apply bg-gray-100 text-gray-800 px-1.5 py-0.5 rounded text-sm font-mono;
}

.prose :deep(pre.hljs) {
  @apply bg-gray-50 border border-gray-200 text-gray-800 p-4 rounded-xl my-4 text-sm font-mono overflow-x-auto;
  box-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px 0 rgba(0, 0, 0, 0.06);
}

.prose :deep(pre.hljs code) {
  @apply bg-transparent text-inherit p-0;
}

.prose :deep(a) { 
  @apply text-blue-600 hover:text-blue-700 hover:underline transition-colors;
}

.prose :deep(strong) { 
  @apply font-semibold text-gray-900;
}

.prose :deep(em) { 
  @apply italic text-gray-700;
}

.prose :deep(table) {
  @apply w-full border-collapse border border-gray-300 my-4;
}

.prose :deep(th) {
  @apply bg-gray-50 border border-gray-300 px-3 py-2 text-left font-semibold text-gray-900;
}

.prose :deep(td) {
  @apply border border-gray-300 px-3 py-2 text-gray-800;
}

/* Message spacing and layout improvements */
.message-container {
  scroll-behavior: smooth;
}

/* Interactive button improvements */
button {
  @apply transition-all duration-200 ease-out;
}

button:active {
  @apply scale-[0.98];
}

/* Remove focus states */
button:focus-visible {
  @apply outline-none;
}

/* Card hover effects */
.group:hover .group-hover\:shadow-lg {
  box-shadow: 0 10px 25px -3px rgba(0, 0, 0, 0.1), 0 4px 6px -2px rgba(0, 0, 0, 0.05);
}

/* Enhanced shadow utilities */
.shadow-card {
  box-shadow: 
    0 1px 3px 0 rgba(0, 0, 0, 0.1), 
    0 1px 2px 0 rgba(0, 0, 0, 0.06);
}

.shadow-card-hover {
  box-shadow: 
    0 4px 6px -1px rgba(0, 0, 0, 0.1), 
    0 2px 4px -1px rgba(0, 0, 0, 0.06);
}

/* Status badge improvements */
.status-badge {
  @apply inline-flex items-center font-medium tracking-wide;
}

/* Loading and activity indicators */
@keyframes shimmer {
  0% {
    background-position: -200px 0;
  }
  100% {
    background-position: calc(200px + 100%) 0;
  }
}

/* Animated ellipsis for status text */
.status-text-animated {
  position: relative;
}

.status-text-animated::after {
  content: "";
  position: absolute;
  left: 100%;
  animation: ellipsis 1.5s infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  25% { content: "."; }
  50% { content: ".."; }
  75% { content: "..."; }
  100% { content: ""; }
}

.shimmer {
  background: linear-gradient(
    90deg,
    #f0f0f0 0px,
    #e0e0e0 40px,
    #f0f0f0 80px
  );
  background-size: 600px;
  animation: shimmer 2s infinite;
}

/* Typography improvements */
.text-balanced {
  text-wrap: balance;
}

/* Backdrop blur support */
.backdrop-blur-sm {
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
}

/* Enhanced gradient backgrounds */
.gradient-border {
  position: relative;
}

.gradient-border::before {
  content: '';
  position: absolute;
  inset: 0;
  padding: 1px;
  background: linear-gradient(to right, #3b82f6, #8b5cf6);
  border-radius: inherit;
  mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
  mask-composite: exclude;
  -webkit-mask-composite: destination-out;
}

/* Message bubble improvements */
.message-bubble {
  word-wrap: break-word;
  overflow-wrap: break-word;
}

/* Improved spacing for nested elements */
.space-y-6 > * + * {
  margin-top: 1.5rem !important;
}

.space-y-8 > * + * {
  margin-top: 2rem !important;
}

.space-y-12 > * + * {
  margin-top: 3rem !important;
}

/* Enhanced error states */
.error-state {
  @apply bg-red-50 border border-red-200 text-red-700 rounded-xl p-4;
}

.error-state .error-icon {
  @apply text-red-500 flex-shrink-0;
}

/* Success states */
.success-state {
  @apply bg-green-50 border border-green-200 text-green-700 rounded-xl p-4;
}

.success-state .success-icon {
  @apply text-green-500 flex-shrink-0;
}

/* Info states */
.info-state {
  @apply bg-blue-50 border border-blue-200 text-blue-700 rounded-xl p-4;
}

.info-state .info-icon {
  @apply text-blue-500 flex-shrink-0;
}

/* Warning states */
.warning-state {
  @apply bg-amber-50 border border-amber-200 text-amber-700 rounded-xl p-4;
}

.warning-state .warning-icon {
  @apply text-amber-500 flex-shrink-0;
}

/* Enhanced container with atmospheric background */
.chat-container {
  position: relative;
  background: 
    radial-gradient(circle at 25% 25%, rgba(99, 102, 241, 0.05) 0%, transparent 50%),
    radial-gradient(circle at 75% 75%, rgba(139, 92, 246, 0.05) 0%, transparent 50%),
    radial-gradient(circle at 50% 100%, rgba(236, 72, 153, 0.03) 0%, transparent 50%),
    linear-gradient(to bottom, #ffffff 0%, #f9fafb 100%);
}

/* Subtle floating elements for atmosphere */
.chat-container::before {
  content: '';
  position: absolute;
  top: 10%;
  left: 10%;
  width: 100px;
  height: 100px;
  background: radial-gradient(circle, rgba(99, 102, 241, 0.1) 0%, transparent 70%);
  border-radius: 50%;
  animation: float 8s ease-in-out infinite;
  pointer-events: none;
}

.chat-container::after {
  content: '';
  position: absolute;
  top: 60%;
  right: 15%;
  width: 80px;
  height: 80px;
  background: radial-gradient(circle, rgba(139, 92, 246, 0.08) 0%, transparent 70%);
  border-radius: 50%;
  animation: float 10s ease-in-out infinite reverse;
  pointer-events: none;
}

/* Improved prose typography hierarchy */
.prose-base {
  font-size: 1rem;
  line-height: 1.7;
}

.prose-base :deep(p) {
  margin-bottom: 1rem;
}

.prose-base :deep(p:last-child) {
  margin-bottom: 0;
}

/* Connection line styling */
.connection-line {
  background: linear-gradient(to bottom, rgba(156, 163, 175, 0.5), transparent);
}

/* Enhanced transitions for reflection cards */
.reflection-card {
  transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
}

.reflection-card:hover {
  transform: translateY(-1px);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1);
}

/* Accessibility improvements */
@media (prefers-reduced-motion: reduce) {
  * {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
  }
  
  .chat-container::before,
  .chat-container::after {
    animation: none;
  }
}

/* Dark mode support preparation */
@media (prefers-color-scheme: dark) {
  /* Add dark mode styles when ready */
}

/* Print styles */
@media print {
  .no-print {
    display: none !important;
  }
  
  .print-break-inside-avoid {
    break-inside: avoid;
  }
  
  .chat-container::before,
  .chat-container::after {
    display: none;
  }
}

/* High contrast mode support */
@media (prefers-contrast: high) {
  .border-gray-100 {
    @apply border-gray-400;
  }
  
  .border-gray-200 {
    @apply border-gray-500;
  }
  
  .text-gray-600 {
    @apply text-gray-800;
  }
  
  .chat-container::before,
  .chat-container::after {
    display: none;
  }
}

/* Left-to-right sweep animation for loading indicator */
@keyframes sweep {
  0% {
    transform: translateX(-100%);
  }
  100% {
    transform: translateX(100%);
  }
}

.animate-sweep {
  animation: sweep 2s ease-in-out infinite;
}

/* Enhanced status indicator styling */
.status-indicator {
  position: relative;
  overflow: hidden;
}

.status-indicator::before {
  content: '';
  position: absolute;
  top: 0;
  left: -100%;
  width: 100%;
  height: 100%;
  background: linear-gradient(
    90deg,
    transparent,
    rgba(156, 163, 175, 0.3),
    transparent
  );
  animation: sweep 2s linear infinite;
}

/* Improved thinking content prose styling */
.prose-sm {
  font-size: 0.875rem;
  line-height: 1.5;
}

.prose-sm :deep(p) {
  margin: 0.5rem 0;
}

.prose-sm :deep(h1),
.prose-sm :deep(h2),
.prose-sm :deep(h3) {
  font-size: 1rem;
  font-weight: 600;
  margin: 0.75rem 0 0.25rem 0;
}

.prose-sm :deep(ul),
.prose-sm :deep(ol) {
  margin: 0.5rem 0;
  padding-left: 1.25rem;
}

.prose-sm :deep(li) {
  margin: 0.125rem 0;
}

.prose-sm :deep(code) {
  background-color: #f3f4f6;
  padding: 0.125rem 0.25rem;
  border-radius: 0.25rem;
  font-size: 0.8rem;
}

.prose-sm :deep(pre) {
  background-color: #f8f9fa;
  padding: 0.75rem;
  border-radius: 0.5rem;
  overflow-x: auto;
  margin: 0.5rem 0;
}

/* Text-only highlight animation for status */
@keyframes text-highlight {
  0% {
    background-position: -100% 50%;
  }
  100% {
    background-position: 200% 50%;
  }
}

.animate-text-highlight {
  background: linear-gradient(
    90deg,
    transparent 20%,
    rgba(59, 130, 246, 0.15) 40%,
    rgba(59, 130, 246, 0.25) 50%,
    rgba(59, 130, 246, 0.15) 60%,
    transparent 80%
  );
  background-size: 200% 100%;
  animation: text-highlight 1.5s ease-in-out infinite;
  background-clip: text;
  -webkit-background-clip: text;
  padding: 0 0.25rem;
  border-radius: 0.25rem;
}

/* ChatGPT-style status text animation */
@keyframes chatgpt-thinking {
  0%, 100% {
    opacity: 0.6;
  }
  50% {
    opacity: 1;
  }
}

/* NEW Keyframes for the shimmer overlay sweep */
@keyframes shimmer-overlay-sweep {
  0% {
    background-position: -150% 0; /* Start highlight off-screen left */
  }
  100% {
    background-position: 150% 0; /* Move highlight off-screen right */
  }
}

/* Enhanced status text with shimmer effect - keep for potential future use */
.status-text-shimmer {
  position: relative;
  font-size: 0.875rem;
  font-weight: 400;
  color: #374151;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  letter-spacing: 0.01em;
  line-height: 1.5;
}

.status-text-shimmer::after { 
  content: attr(data-text);
  position: absolute;
  left: 0; 
  top: 0;
  right: 0;
  bottom: 0;
  pointer-events: none;
  background: linear-gradient(
    90deg,
    transparent 30%,
    rgba(200, 200, 220, 0.8) 45%,
    rgba(230, 230, 255, 0.9) 50%,
    rgba(200, 200, 220, 0.8) 55%,
    transparent 70%
  );
  background-size: 300% 100%;
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  animation: shimmer-overlay-sweep 4s linear infinite;
}

/* ChatGPT-style typography improvements */
.prose {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-size: 1rem;
  line-height: 1.7;
  color: #374151;
}

.prose :deep(p) {
  margin-bottom: 1rem;
  font-weight: 400;
  line-height: 1.7;
}

.prose :deep(h1), 
.prose :deep(h2), 
.prose :deep(h3) {
  font-weight: 600;
  color: #111827;
  margin-top: 1.5rem;
  margin-bottom: 0.75rem;
}

.prose :deep(ul), 
.prose :deep(ol) {
  margin: 1rem 0;
  padding-left: 1.5rem;
}

.prose :deep(li) {
  margin: 0.25rem 0;
  line-height: 1.6;
}

.prose :deep(code:not(.hljs)) {
  background-color: #f3f4f6;
  color: #1f2937;
  padding: 0.125rem 0.375rem;
  border-radius: 0.375rem;
  font-size: 0.875rem;
  font-family: 'SF Mono', Monaco, 'Cascadia Code', 'Roboto Mono', Consolas, 'Courier New', monospace;
  font-weight: 500;
}

.prose :deep(pre.hljs) {
  background-color: #f8fafc;
  border: 1px solid #e5e7eb;
  border-radius: 0.75rem;
  padding: 1rem;
  margin: 1rem 0;
  font-size: 0.875rem;
  overflow-x: auto;
  font-family: 'SF Mono', Monaco, 'Cascadia Code', 'Roboto Mono', Consolas, 'Courier New', monospace;
}

/* Improved button styling for expandable sections */
button {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  transition: all 0.15s ease;
}

button:hover {
  transform: none;
  color: #1f2937 !important;
}

/* ChatGPT-style expandable section styling */
.text-sm.text-gray-500 {
  font-size: 0.875rem;
  font-weight: 400;
  color: #6b7280;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
}

.bg-gray-50 {
  background-color: #f9fafb;
  border: 1px solid #f3f4f6;
}

/* User message styling improvements */
.bg-gray-100 {
  background-color: #f3f4f6;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-size: 1rem;
  line-height: 1.6;
  color: #1f2937;
}

/* Welcome screen improvements */
.text-2xl {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-weight: 500;
  color: #111827;
  letter-spacing: -0.01em;
}

/* Suggestion pills styling */
.px-4.py-2.bg-gray-100 {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-size: 0.875rem;
  font-weight: 400;
  background-color: #f3f4f6;
  color: #374151;
  border: 1px solid #e5e7eb;
  transition: all 0.15s ease;
}

.px-4.py-2.bg-gray-100:hover {
  background-color: #e5e7eb;
  border-color: #d1d5db;
  transform: translateY(-1px);
}

/* Thinking content - muted and subtle styling */
.thinking-content {
  font-size: 0.8rem;
  line-height: 1.4;
  color: #6b7280;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-weight: 400;
}

.thinking-content :deep(p) {
  margin: 0.4rem 0;
  color: #6b7280;
  font-weight: 400;
  line-height: 1.4;
}

.thinking-content :deep(p:first-child) {
  margin-top: 0;
}

.thinking-content :deep(p:last-child) {
  margin-bottom: 0;
}

.thinking-content :deep(h1), 
.thinking-content :deep(h2), 
.thinking-content :deep(h3) {
  font-size: 0.85rem;
  font-weight: 600;
  color: #4b5563;
  margin: 0.75rem 0 0.25rem 0;
}

.thinking-content :deep(ul), 
.thinking-content :deep(ol) {
  margin: 0.5rem 0;
  padding-left: 1rem;
  color: #6b7280;
}

.thinking-content :deep(li) {
  margin: 0.1rem 0;
  color: #6b7280;
}

.thinking-content :deep(strong) {
  font-weight: 600;
  color: #4b5563;
}

.thinking-content :deep(em) {
  font-style: italic;
  color: #6b7280;
}

.thinking-content :deep(code) {
  background-color: #f8f9fa;
  color: #6b7280;
  padding: 0.1rem 0.3rem;
  border-radius: 0.25rem;
  font-size: 0.75rem;
  font-family: 'SF Mono', Monaco, 'Cascadia Code', 'Roboto Mono', Consolas, 'Courier New', monospace;
}

.thinking-content :deep(blockquote) {
  border-left: 2px solid #d1d5db;
  padding-left: 0.75rem;
  margin: 0.5rem 0;
  color: #6b7280;
  font-style: italic;
}

/* Subtle border improvements */
.bg-gray-50\/70 {
  background-color: rgba(249, 250, 251, 0.7);
}

.border-gray-100\/50 {
  border-color: rgba(243, 244, 246, 0.5);
}

.border-gray-200\/50 {
  border-color: rgba(229, 231, 235, 0.5);
}

/* Planning content - muted and subtle styling (matching thinking content) */
.planning-content {
  font-size: 0.8rem;
  line-height: 1.4;
  color: #6b7280;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-weight: 400;
}

.planning-content > div {
  margin: 0.4rem 0;
  color: #6b7280;
  font-weight: 400;
  line-height: 1.4;
}

.planning-content > div:first-child {
  margin-top: 0;
}

.planning-content > div:last-child {
  margin-bottom: 0;
}

.planning-content strong {
  font-weight: 600;
  color: #4b5563;
}

/* Reflection content - muted and subtle styling (matching thinking and planning content) */
.reflection-content {
  font-size: 0.8rem;
  line-height: 1.4;
  color: #6b7280;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-weight: 400;
}

.reflection-content > div {
  margin: 0.4rem 0;
  color: #6b7280;
  font-weight: 400;
  line-height: 1.4;
}

.reflection-content > div:first-child {
  margin-top: 0;
}

.reflection-content > div:last-child {
  margin-bottom: 0;
}

.reasoning-steps-list {
  /* Add any specific container styles if needed, but mostly handled by li */
}

.reasoning-step-item::before { /* Vertical line */
  content: '';
  position: absolute;
  left: 10px; /* Position of the line from the left edge of li */
  top: 0;
  bottom: 0;
  width: 1px;
  background-color: #e5e7eb; /* gray-200 */
}

.reasoning-step-item:first-child::before {
  top: 12px; /* Start line from below the bullet on the first item */
}

.reasoning-step-item:last-child::before {
  bottom: auto; /* Stop line at the bullet on the last item */
  height: 12px;
}

.reasoning-step-item::after { /* Bullet dot */
  content: '';
  position: absolute;
  left: 7px; /* Center the dot on the line (10px - (6px/2)) */
  top: 8px;  /* Adjust for vertical alignment with text (approx 0.5em for text-sm) */
  width: 7px;
  height: 7px;
  background-color: #9ca3af; /* gray-400 */
  border-radius: 50%;
  border: 1px solid #e5e7eb; /* gray-200, to blend with line */
  z-index: 1; /* Ensure dot is above the line */
}

/* Remove line for the last item if it's the only item */
.reasoning-step-item:only-child::before {
    display: none;
}

/* Adjust padding for the content of the list item */
.reasoning-step-item > div:first-of-type { 
  /* Ensure text content doesn't overlap with the line/bullet */
  /* padding-left: already handled by pl-8 on li, adjust if needed */
}
</style>
