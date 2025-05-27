<script setup lang="ts">
import { ref, watch, nextTick } from 'vue';
import type { Message, DisplayToolResponse, GroupedToolResponse } from './composables/useChatState';
import type { TimelineEvent } from './composables/useToolStateandLogic';
import { ChevronDownIcon, ChevronRightIcon, ArrowPathIcon, XCircleIcon, SparklesIcon } from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';
import { marked } from 'marked';
import hljs from 'highlight.js';
import { 
  LightBulbIcon, 
  DocumentTextIcon, 
  AdjustmentsHorizontalIcon,
  CheckCircleIcon 
} from '@heroicons/vue/24/outline';

import ToolDisplay from './ToolDisplay.vue';

// --- Props ---
const props = defineProps<{
  messages: Message[];
  isLoading: boolean;
  activeToolCallInfo: { name: string; iconComponent: any | null } | null;
  expandedTools: { [key: string]: boolean };
  subAgentTimelines?: Record<string, {
    events: Array<TimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>;
  prettyPrintFn: (data: any) => string;
  hasFinalContentStarted: boolean;
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleToolExpansion', callId: string): void;
  (e: 'copyToClipboard', text: string): void;
  (e: 'retryToolCall', toolCall: DisplayToolResponse): void;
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
      // Ensure hljs class is present for styling
      return `<pre class="hljs custom-scrollbar"><code class="language-${validLanguage ? language : 'plaintext'}">${highlightedCode}</code></pre>`;
    }
  }
});

// --- Local State & Logic for this component ---
const messageContainer = ref<HTMLDivElement | null>(null);
const autoScroll = ref(true);

const getMarkedContent = (content: string): string => {
  try {
    const rawHtml = marked(content) as string;
    return rawHtml;
  } catch (e) {
    console.error('[ChatMessageDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`; // Added error styling
  }
}

const scrollToBottom = async () => {
  if (!autoScroll.value || !messageContainer.value) return;
  await nextTick();
  if (messageContainer.value) {
      messageContainer.value.scrollTop = messageContainer.value.scrollHeight;
  }
};

watch(() => props.messages.length, () => scrollToBottom(), { flush: 'post' });
watch(() => props.messages[props.messages.length - 1]?.content, () => scrollToBottom(), { flush: 'post' });
watch(() => props.messages[props.messages.length - 1]?.toolResponses?.length, () => scrollToBottom(), { flush: 'post' });
watch(() => props.messages[props.messages.length - 1]?.planDetails?.status, 
  (newStatus) => { if (newStatus && newStatus !== 'pending') scrollToBottom(); }, 
  { flush: 'post', deep: true }
);

const parsePlanContent = (text: string) => {
  try {
    const parsed = JSON.parse(text);
    if (parsed && (parsed.thoughts || parsed.plan)) {
      return parsed;
    }
  } catch {}
  return null;
};

const shouldShowPlanDetailsAtMainLevel = (message: Message) => {
  return message.planDetails && (!message.toolResponses || message.toolResponses.length === 0 || (message.toolResponses[0] && message.toolResponses[0].execution_context?.agent_name === 'MasterAgent'));
};

const shouldShowReflectionAtMainLevel = (message: Message) => {
  return message.reflectionDetails && message.reflectionDetails.steps.length > 0 && message.reflectionDetails.finalStatus;
};

</script>

<template>
  <div ref="messageContainer" class="flex-1 overflow-y-auto p-4 space-y-4 custom-scrollbar">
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
      <div v-else-if="message.role === 'assistant'" class="flex flex-col space-y-3">

         <!-- 1. Display Indicator (if applicable) -->
         <div v-if="messageIndex === messages.length - 1 && activeToolCallInfo"
              class="flex items-center justify-start pl-1 py-2 text-sm text-gray-600 h-8">
          <div class="flex items-center space-x-2 bg-white px-3 py-1.5 rounded-lg shadow-sm border border-gray-200">
            <component
              v-if="activeToolCallInfo.iconComponent"
              :is="activeToolCallInfo.iconComponent"
              :class="['h-5 w-5', activeToolCallInfo.name && activeToolCallInfo.name.toLowerCase().includes('planning') ? 'text-purple-500 animate-pulse' : activeToolCallInfo.name && activeToolCallInfo.name.toLowerCase().includes('thinking') ? 'text-blue-500 animate-pulse' : 'text-gray-400']"
            />
            <span class="character-highlight-text">
              <span v-for="(char, index) in activeToolCallInfo.name.split('')" :key="index" :style="{ animationDelay: `${index * 0.08}s` }">
                {{ char === ' ' ? '&nbsp;' : char }}
              </span>
            </span>
          </div>
        </div>

         <!-- 2. Display Planner Output (Only for MasterAgent) -->
         <div v-if="message.planDetails && shouldShowPlanDetailsAtMainLevel(message)" class="my-2">
           <div class="bg-gradient-to-r from-purple-50 to-indigo-50 rounded-lg shadow-sm border border-purple-200 overflow-hidden">
             <button 
               @click="message.planDetails && (message.planDetails.isExpanded = !message.planDetails.isExpanded)" 
               class="flex items-center justify-between w-full text-left px-4 py-3 hover:bg-purple-100/50 focus:outline-none focus:ring-2 focus:ring-purple-500 focus:ring-inset transition-colors"
             >
               <span class="flex items-center gap-2">
                 <SparklesIconSolid class="h-5 w-5 text-purple-600" />
                 <span class="font-medium text-gray-900">
                   Agent Plan
                   <span v-if="message.planDetails.status === 'error'" class="text-red-600 text-sm ml-2">(Error)</span>
                 </span>
                </span>
               <ChevronDownIcon 
                 v-if="message.planDetails" 
                 :class="['h-5 w-5 text-gray-500 transition-transform duration-200', message.planDetails.isExpanded ? 'rotate-180' : '']" 
               />
                </button>
             
             <Transition name="plan-expand">
               <div v-if="message.planDetails && message.planDetails.isExpanded" class="px-4 pb-4 pt-3 border-t border-purple-200 bg-white">
                 <!-- Error state -->
                 <div v-if="message.planDetails.error" class="mt-2">
                   <div class="bg-red-50 border border-red-200 rounded-lg p-3">
                     <p class="text-sm font-medium text-red-800 mb-1">Planning Error:</p>
                     <p class="text-sm text-red-700">{{ typeof message.planDetails.error === 'string' ? message.planDetails.error : message.planDetails.error.message }}</p>
                     <pre v-if="typeof message.planDetails.error === 'object' && message.planDetails.error.details" class="mt-2 text-xs bg-red-100 p-2 rounded overflow-x-auto text-red-800 custom-scrollbar">{{ prettyPrintFn(message.planDetails.error.details) }}</pre>
                   </div>
                 </div>
                 
                 <!-- Plan content -->
                 <div v-else-if="message.planDetails.text && message.planDetails.text.trim() !== ''" class="mt-2">
                   <!-- Try to parse and format the plan -->
                   <div v-if="parsePlanContent(message.planDetails.text)" class="space-y-3 text-sm text-gray-800">
                     <div v-if="parsePlanContent(message.planDetails.text).thoughts" class="space-y-1">
                       <h4 class="font-semibold text-gray-700 flex items-center gap-1.5"><LightBulbIcon class="h-4 w-4 text-amber-500" />Reasoning</h4>
                       <p class="leading-relaxed pl-6">{{ parsePlanContent(message.planDetails.text).thoughts }}</p>
                     </div>
                     
                     <div v-if="parsePlanContent(message.planDetails.text).plan && parsePlanContent(message.planDetails.text).plan.length > 0" class="space-y-1">
                       <h4 class="font-semibold text-gray-700 flex items-center gap-1.5"><DocumentTextIcon class="h-4 w-4 text-blue-500" />Execution Plan</h4>
                       <ol class="list-decimal list-inside space-y-1.5 pl-6">
                         <li v-for="(step, index) in parsePlanContent(message.planDetails.text).plan" :key="index" class="leading-relaxed">{{ step }}</li>
                       </ol>
                     </div>
                   </div>
                   
                   <!-- Fallback to raw display if parsing fails -->
                   <pre v-else class="text-xs bg-gray-50 p-3 rounded-lg overflow-x-auto text-gray-700 border border-gray-200 custom-scrollbar">{{ message.planDetails.text }}</pre>
                 </div>
                 
                 <!-- No plan message -->
                 <p v-else-if="!message.planDetails.error" class="mt-2 text-sm text-gray-500 italic">The agent processed this request without requiring explicit planning steps.</p>
               </div>
             </Transition>
           </div>
         </div>

         <!-- 3. Display Reflection details (Only for MasterAgent) -->
         <div v-if="message.reflectionDetails && message.reflectionDetails.steps.length > 0 && shouldShowReflectionAtMainLevel(message)" class="my-2">
           <div class="bg-gradient-to-r from-amber-50 to-orange-50 rounded-lg shadow-sm border border-amber-200 overflow-hidden">
             <div class="px-4 py-3 flex items-center gap-2">
               <SparklesIcon class="h-5 w-5 text-amber-600" />
               <span class="font-medium text-gray-900">Self-Reflection</span>
               <span v-if="message.reflectionDetails.finalStatus" class="text-sm text-gray-600">
                 ({{ message.reflectionDetails.finalStatus.replace(/_/g, ' ') }})
               </span>
             </div>
             <div class="px-4 pb-4 pt-3 space-y-2 bg-white border-t border-amber-200">
               <template v-for="(step, index) in message.reflectionDetails.steps" :key="index">
                 <div v-if="step.type === 'assessment'" class="flex items-start gap-2 text-sm">
                   <AdjustmentsHorizontalIcon class="h-4 w-4 text-amber-600 mt-0.5 flex-shrink-0" />
                   <div>
                     <span class="font-medium text-gray-700">{{ step.summary || 'Assessment' }}</span>
                     <span v-if="step.is_adequate !== undefined" :class="['ml-2 text-xs px-2 py-0.5 rounded-full font-medium', step.is_adequate ? 'bg-green-100 text-green-700' : 'bg-red-100 text-red-700']">
                       {{ step.is_adequate ? 'Adequate' : 'Needs Refinement' }}
                     </span>
                   </div>
                 </div>
                 
                 <div v-else-if="step.type === 'refinement_start'" class="flex items-center gap-2 text-sm text-gray-700">
                   <DocumentTextIcon class="h-4 w-4 text-blue-600 flex-shrink-0" />
                   <span>Refining response...</span>
                 </div>
                 
                 <div v-else-if="step.type === 'refinement_end'" class="flex items-center gap-2 text-sm text-gray-700">
                   <CheckCircleIcon class="h-4 w-4 text-green-600 flex-shrink-0" />
                   <span>Refinement complete.</span>
                 </div>
                 
                 <div v-else-if="step.type === 'reflection_end'" class="flex items-center gap-2 text-sm text-gray-700">
                   <CheckCircleIcon class="h-4 w-4 text-green-600 flex-shrink-0" />
                   <span>Reflection {{ step.status || 'completed' }}.</span>
                 </div>
               </template>
                </div>
            </div>
         </div>

         <!-- 4. Assistant Text Content (Now after plan) -->
         <!-- Only render this div if there's actual content OR if there's no plan and no tools (to avoid empty assistant bubbles) -->
         <div v-if="message.content && message.content.trim() !== ''" 
              class="bg-gray-100 rounded-lg px-4 py-3 max-w-none">
              <div v-html="getMarkedContent(message.content)" class="prose prose-sm max-w-none"></div>
         </div>

         <!-- 5. Tool Display Area (Now after plan and content) -->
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
              class="text-sm text-gray-500 italic py-2">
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

/* Plan expansion animation */
.plan-expand-enter-active,
.plan-expand-leave-active {
  transition: all 0.3s ease-out;
  max-height: 1000px; /* Increased for potentially long content */
}

.plan-expand-enter-from,
.plan-expand-leave-to {
  opacity: 0;
  max-height: 0;
  padding-top: 0;
  padding-bottom: 0;
  margin-top: 0;
  margin-bottom: 0;
  overflow: hidden;
}

/* Tool card styles */
.tool-content-header {
  @apply text-xs font-semibold text-gray-600 uppercase tracking-wide mb-1.5;
}

.tool-data-display {
  @apply bg-gray-50 text-gray-800 p-3 rounded-md text-xs font-mono overflow-x-auto border border-gray-200;
}

.tool-error-display {
  @apply bg-red-50 text-red-800 border-red-200;
}

.tool-result-display {
  @apply bg-emerald-50 text-emerald-800 border-emerald-200;
}

.copy-button {
  @apply absolute top-2 right-2 p-1.5 bg-white/80 hover:bg-white rounded-md shadow-sm opacity-0 transition-all duration-200 border border-gray-200;
}

.relative:hover .copy-button {
  @apply opacity-100;
}

/* Nested tool styles */
.nested-tool-event {
  @apply relative;
}

.nested-args {
  @apply text-xs bg-gray-100;
}

/* Status pill improvements */
.status-pill {
  @apply inline-flex items-center justify-center min-w-[60px];
}

.custom-scrollbar::-webkit-scrollbar { width: 6px; height: 6px; }
.custom-scrollbar::-webkit-scrollbar-track { @apply bg-gray-100 rounded-full; }
.custom-scrollbar::-webkit-scrollbar-thumb { @apply bg-gray-300 rounded-full; }
.custom-scrollbar::-webkit-scrollbar-thumb:hover { @apply bg-gray-400; }

/* Adjusted prose pre/code styling for highlight.js compatibility */
.prose :deep(pre.hljs) { /* Target pre with hljs class */
  background-color: #f3f4f6; /* Tailwind gray-100 */
  color: #1f2937; /* Tailwind gray-800 */
  padding: 1rem;
  border-radius: 0.375rem; /* 6px */
  overflow-x: auto;
  margin-top: 1em;
  margin-bottom: 1em;
}

.prose :deep(pre.hljs code) {
  background-color: transparent;
  color: inherit;
  padding: 0;
}

/* Fallback for non-highlighted code if any, can be removed if hljs always applies */
.prose :deep(code:not(.hljs)) { 
  background-color: #e5e7eb; /* Tailwind gray-200 */
  color: #111827; /* Tailwind gray-900 */
  padding: 0.125rem 0.25rem;
  border-radius: 0.25rem;
  font-size: 0.875em;
}
</style>
