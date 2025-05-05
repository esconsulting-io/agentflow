<script setup lang="ts">
import { computed } from 'vue';
// Import necessary types (ensure these are exported from useChatState.ts or a dedicated types file)
import type { GroupedToolResponse, DisplayToolResponse } from './composables/useChatState';
// Import Icons needed for display
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ArrowPathIcon,
  XCircleIcon,
  ClipboardDocumentIcon,
  CalculatorIcon,
  CloudIcon,
  RectangleGroupIcon,
  BeakerIcon // Example placeholder for unknown tool
} from '@heroicons/vue/24/solid'; // Or outline as preferred
// *** Need marked and hljs if using getMarkedContent locally ***
import { marked } from 'marked';
import hljs from 'highlight.js';

// --- Props ---
const props = defineProps<{
  groupedToolResponses: GroupedToolResponse[];
  expandedTools: { [key: string]: boolean };
  // Add subAgentTimelines if rendering directly here, or make SubAgentTimeline component
  subAgentTimelines?: Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>>; // Optional for now
  prettyPrintFn: (data: any) => string;
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleToolExpansion', groupId: string): void;
  (e: 'copyToClipboard', text: string): void;
  (e: 'retryToolCall', toolCall: DisplayToolResponse): void; // Define if retry happens here
}>();

// --- Configure marked ONCE during setup (if needed here) ---
// It's better practice to configure this globally (e.g., in main.ts) or via a composable.
// Re-adding config here temporarily to resolve the error, but consider refactoring.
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
      try { return `<pre><code class="hljs">${hljs.highlightAuto(code).value}</code></pre>` } catch { /* ignore */ }
      return `<pre><code>${code}</code></pre>`
    }
  }
});
// --- End marked configuration ---

// --- Local Helpers ---

// Copy helper function here (Consider moving to useClipboard composable later)
const copyToClipboardLocal = (text: string) => {
  emit('copyToClipboard', text); // Emit to parent to handle actual copy
};

// Pretty Print helper function (Consider moving to composable/util later)
const prettyPrint = props.prettyPrintFn;

// *** Reinstate getMarkedContent function ***
const getMarkedContent = (content: string): string => {
  if (!content) return '';
  try {
    const rawHtml = marked(content) as string; // Assuming sync operation
    // SANITIZE if needed
    return rawHtml;
  } catch (e) {
    console.error('[ToolDisplay] Error rendering markdown:', e);
    return `<p>Error rendering content.</p>`;
  }
};
// *** End reinstate ***

// Helper to determine icon based on group/call
const getIconComponent = (iconName: string | null | undefined) => {
    switch (iconName) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return RectangleGroupIcon;
        default: return BeakerIcon; // Default/placeholder icon
    }
};

// Constants (if needed, e.g., for retry logic display)
const MAX_RETRIES = 3; // Or pass as prop if configurable

</script>

<template>
  <!-- Container for all tool groups -->
  <div class="pl-4 pt-2 space-y-1.5">
    <template v-for="group in groupedToolResponses" :key="group.id">
      <!-- Individual Tool Group Card -->
      <div :class="[
          'bg-white border border-gray-200 rounded-md overflow-hidden text-sm',
           // Conditional styling for sub-agents
           { 'border-l-4 border-indigo-300': group.type === 'sub_agent' }
      ]">
        <!-- Tool/Sub-Agent Header Row (Accordion Trigger) -->
        <div
          @click="emit('toggleToolExpansion', group.id)"
          class="flex items-center justify-between px-3 py-1.5 hover:bg-gray-50 transition-colors duration-150 cursor-pointer"
        >
          <!-- Left Side: Icon, Name, Count/Type -->
          <div class="flex items-center space-x-1.5">
            <component :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" class="h-3.5 w-3.5 text-gray-400 flex-shrink-0"></component>
            <component
              :is="getIconComponent(group.icon)"
              :class="['h-4 w-4 flex-shrink-0', group.type === 'sub_agent' ? 'text-indigo-600' : 'text-gray-500']"
              aria-hidden="true"
            />
            <span class="font-medium text-gray-700 truncate" :title="group.name">{{ group.name }}</span>
            <!-- Tool Count -->
            <span v-if="group.type === 'tool' && group.count > 1" class="text-xs text-gray-500 whitespace-nowrap">({{ group.count }} calls)</span>
            <!-- Sub-Agent Label -->
            <span v-if="group.type === 'sub_agent'" class="text-xs text-indigo-600 font-medium whitespace-nowrap">(Sub-Agent)</span>
            <!-- *** ADDED: Display stepCount for completed/error sub-agents *** -->
            <span v-if="group.type === 'sub_agent' && group.stepCount !== undefined && (group.status === 'completed' || group.status === 'error')"
                  class="text-xs text-gray-500 ml-1">
              ({{ group.stepCount }} {{ group.stepCount === 1 ? 'step' : 'steps' }})
            </span>
          </div>

          <!-- Right Side: Status Indicator -->
          <span :class="['text-xs px-1.5 py-0.5 rounded-full flex items-center space-x-1 flex-shrink-0',
              group.status === 'error' ? 'bg-red-100 text-red-700' :
              group.status === 'processing' ? 'bg-yellow-100 text-yellow-700' :
              group.status === 'mixed' ? 'bg-orange-100 text-orange-700' :
              'bg-green-100 text-green-700'
          ]">
             <template v-if="group.status === 'processing' || group.status === 'mixed'">
                 <ArrowPathIcon class="h-3 w-3 animate-spin" />
             </template>
             <template v-else-if="group.status === 'error'">
                 <XCircleIcon class="h-3.5 w-3.5" />
             </template>
             <span>
               {{ group.status === 'processing' ? 'Running' : group.status === 'error' ? 'Error' : group.status === 'mixed' ? 'Mixed' : 'Done' }}
             </span>
          </span>
        </div>

        <!-- Expanded Accordion Content -->
        <Transition name="accordion">
          <div v-if="expandedTools[group.id]"
               class="border-t border-gray-200 p-3 space-y-3 bg-gray-50/50">

             <!-- === Render TOOL GROUP Details === -->
             <template v-if="group.type === 'tool'">
                <template v-for="(call, callIndex) in group.calls" :key="call.tool_call_id || `${group.id}_call_${callIndex}`">
                  <div class="border-b border-gray-100 last:border-b-0 pb-2 last:pb-0">
                     <!-- Call Index (Optional) -->
                     <p v-if="group.calls.length > 1" class="text-xs text-gray-400 mb-1">Call {{ callIndex + 1 }}</p>

                     <!-- Arguments -->
                     <div v-if="call.arguments && Object.keys(call.arguments).length > 0" class="mb-2">
                       <h6 class="text-xs font-semibold text-gray-500 mb-0.5">Arguments:</h6>
                       <div class="relative group/copy">
                         <pre class="text-xs text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1.5 rounded border border-gray-100 pr-6">{{ prettyPrint(call.arguments) }}</pre>
                         <button @click="copyToClipboardLocal(prettyPrint(call.arguments))"
                                 title="Copy arguments"
                                 class="absolute top-1 right-1 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity">
                           <ClipboardDocumentIcon class="h-3.5 w-3.5"/>
                         </button>
                       </div>
                     </div>
                     <div v-else class="mb-2">
                        <h6 class="text-xs font-semibold text-gray-500 mb-0.5">Arguments:</h6>
                        <p class="text-xs text-gray-500 italic">[No arguments provided]</p>
                     </div>

                     <!-- Result/Error -->
                     <div v-if="call.status && call.status !== 'processing'">
                          <h6 class="text-xs font-semibold mb-0.5" :class="call.status === 'error' ? 'text-red-600' : 'text-gray-600'">
                              {{ call.status === 'error' ? 'Error:' : 'Result:' }}
                          </h6>
                          <div class="relative group/copy">
                            <pre :class="['text-xs overflow-x-auto whitespace-pre-wrap break-words p-1.5 rounded border pr-6', call.status === 'error' ? 'text-red-600 bg-red-50 border-red-100' : 'text-gray-600 bg-white border-gray-100']">{{ prettyPrint(call.result) }}</pre>
                            <button @click="copyToClipboardLocal(prettyPrint(call.result))"
                                    title="Copy result"
                                    class="absolute top-1 right-1 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity">
                               <ClipboardDocumentIcon class="h-3.5 w-3.5"/>
                            </button>
                          </div>
                          <!-- Retry Button -->
                          <div v-if="call.status === 'error'" class="mt-1.5 flex items-center">
                              <button
                                  v-if="!call.retryCount || call.retryCount < MAX_RETRIES"
                                  @click="emit('retryToolCall', call)"
                                  class="text-xs bg-red-100 hover:bg-red-200 text-red-700 px-2 py-0.5 rounded transition-colors flex items-center space-x-1">
                                  <ArrowPathIcon class="h-3 w-3"/>
                                  <span>Retry</span>
                              </button>
                              <span v-else class="text-xs text-red-500 italic ml-1"> (Max retries reached)</span>
                          </div>
                     </div>
                     <!-- Processing Indicator (Optional, might be redundant with header) -->
                     <!-- <p v-else class="text-xs text-yellow-600 italic">Processing...</p> -->
                  </div>
                </template>
             </template>

             <!-- === Render SUB-AGENT Details (Timeline) === -->
             <template v-else-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id">
                 <!-- Check if timeline data exists -->
                 <template v-if="subAgentTimelines && subAgentTimelines[group.subAgentCall.tool_call_id] && subAgentTimelines[group.subAgentCall.tool_call_id].length > 0">
                    <!-- Timeline Events -->
                    <div class="space-y-2">
                       <template v-for="timelineEvent in subAgentTimelines[group.subAgentCall.tool_call_id]" :key="timelineEvent.id">
                           <!-- Thought Block -->
                           <div v-if="timelineEvent.type === 'thought' && timelineEvent.data.content?.trim()"
                                class="prose prose-sm text-xs my-1 p-1.5 bg-indigo-50 border border-indigo-100 rounded max-w-none">
                               <div v-html="getMarkedContent(timelineEvent.data.content)"></div>
                           </div>

                           <!-- Nested Tool Call Block -->
                           <div v-else-if="timelineEvent.type === 'tool'"
                                class="ml-2 border-l-2 border-blue-300 pl-3 py-1.5 my-1 bg-blue-50 rounded text-xs space-y-1">
                               <!-- Nested Header -->
                               <div class="flex items-center space-x-1.5 text-gray-600">
                                    <component :is="getIconComponent(timelineEvent.data.icon)" class="h-3.5 w-3.5 flex-shrink-0 text-blue-600" />
                                    <span class="font-medium">{{ timelineEvent.data.name }}</span>
                                    <!-- Indicate status -->
                                     <span v-if="timelineEvent.data.status === 'error'" class="text-red-600">(Error)</span>
                                     <span v-else-if="timelineEvent.data.status === 'processing'" class="text-yellow-600">(Running...)</span>
                               </div>
                               <!-- Nested Arguments -->
                               <div v-if="timelineEvent.data.arguments && Object.keys(timelineEvent.data.arguments).length > 0" >
                                  <h6 class="text-xs font-semibold text-gray-500 mb-0.5">Args:</h6>
                                   <div class="relative group/copy">
                                     <pre class="text-xs text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1 rounded border border-gray-100 pr-6">{{ prettyPrint(timelineEvent.data.arguments) }}</pre>
                                     <button @click="copyToClipboardLocal(prettyPrint(timelineEvent.data.arguments))"
                                             title="Copy arguments"
                                             class="absolute top-0.5 right-0.5 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity">
                                       <ClipboardDocumentIcon class="h-3 w-3"/>
                                     </button>
                                   </div>
                               </div>
                               <!-- Nested Result/Error -->
                               <div v-if="timelineEvent.data.status && timelineEvent.data.status !== 'processing'">
                                   <h6 :class="['text-xs font-semibold mb-0.5', timelineEvent.data.status === 'error' ? 'text-red-600' : 'text-gray-600']">
                                       {{ timelineEvent.data.status === 'error' ? 'Err:' : 'Res:' }}
                                   </h6>
                                   <div class="relative group/copy">
                                      <pre :class="['text-xs overflow-x-auto whitespace-pre-wrap break-words p-1 rounded border pr-6', timelineEvent.data.status === 'error' ? 'text-red-600 bg-red-50 border-red-100' : 'text-gray-600 bg-white border-gray-100']">{{ prettyPrint(timelineEvent.data.result) }}</pre>
                                      <button @click="copyToClipboardLocal(prettyPrint(timelineEvent.data.result))"
                                              title="Copy result"
                                              class="absolute top-0.5 right-0.5 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity">
                                          <ClipboardDocumentIcon class="h-3 w-3"/>
                                      </button>
                                   </div>
                                   <!-- Nested Retry -->
                                    <div v-if="timelineEvent.data.status === 'error'" class="mt-1 flex items-center">
                                        <button
                                            v-if="!timelineEvent.data.retryCount || timelineEvent.data.retryCount < MAX_RETRIES"
                                            @click="emit('retryToolCall', timelineEvent.data)"
                                            class="text-xs bg-red-100 hover:bg-red-200 text-red-700 px-1.5 py-0.5 rounded transition-colors flex items-center space-x-1">
                                            <ArrowPathIcon class="h-2.5 w-2.5"/>
                                            <span>Retry</span>
                                        </button>
                                        <span v-else class="text-xs text-red-500 italic ml-1">(Max retries)</span>
                                    </div>
                               </div>
                           </div>
                       </template>
                    </div>
                 </template>
                 <!-- Message if no timeline events -->
                 <p v-else class="text-xs text-gray-500 italic">
                    {{ group.subAgentCall.status === 'processing' ? 'Processing sub-agent tasks...' : '[No timeline details available]' }}
                 </p>
             </template>

          </div>
        </Transition>
      </div>
    </template>
  </div>
</template>

<style scoped>
/* Add styles specific to ToolDisplay if needed */
/* Ensure accordion transition styles are available (either globally or defined here) */
.accordion-enter-active,
.accordion-leave-active {
  transition: all 0.3s ease-out;
  max-height: 1000px; /* Adjust max-height if needed for large content */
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
   /* Ensure borders collapse too if needed */
   border-top-width: 0;
   border-bottom-width: 0;
}

.accordion-enter-to,
.accordion-leave-from {
  opacity: 1;
  max-height: 1000px; /* Should match enter-active */
}

/* Scoped prose styles if needed specifically here */
.prose {
  max-width: none;
}
.prose pre {
  background-color: #f8f9fa; /* Example */
   padding: 0.5rem; /* Smaller padding */
   margin: 0.25rem 0; /* Smaller margin */
   /* ... other pre styles ... */
}
.prose code {
  background-color: #f3f4f6; /* Example */
  /* ... other code styles ... */
}

/* Ensure overflow styles are available */
/* REMOVE THESE PLACEHOLDERS */
/*
.overflow-x-auto {

}
.whitespace-pre-wrap {

}
.break-words {

}
*/
</style>
