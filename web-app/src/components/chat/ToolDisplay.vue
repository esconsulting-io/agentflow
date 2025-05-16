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
  BeakerIcon,
  ChatBubbleLeftEllipsisIcon // For thoughts/content from sub-agent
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
  if (!content || typeof content !== 'string') return ''; // Ensure content is a string
  try {
    const rawHtml = marked(content) as string;
    return rawHtml;
  } catch (e) {
    console.error('[ToolDisplay] Error rendering markdown:', e);
    return `<p>Error rendering content.</p>`;
  }
};
// *** End reinstate ***

// Helper to determine icon based on group/call
const getIconComponent = (iconName: string | null | undefined, itemType?: 'tool' | 'sub_agent' | 'thought') => {
    if (itemType === 'thought') return ChatBubbleLeftEllipsisIcon;
    switch (iconName) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return RectangleGroupIcon;
        default: return BeakerIcon; // Default/placeholder icon
    }
};

// Constants (if needed, e.g., for retry logic display)
const MAX_RETRIES = 3; // Or pass as prop if configurable

// Helper to safely get tool_activity data
const getToolDataFromTimelineEvent = (timelineEventData: any): DisplayToolResponse | null => {
    // Check for essential properties of a DisplayToolResponse-like object
    if (timelineEventData && typeof timelineEventData === 'object' && 'name' in timelineEventData && 'status' in timelineEventData) {
        return timelineEventData as DisplayToolResponse;
    }
    console.warn("Timeline event data does not conform to DisplayToolResponse structure", timelineEventData);
    return null;
}

// Helper for status color and text (copied from your provided file but ensure they exist)
const getStatusColor = (status: string | undefined) => {
  if (status === 'error') return 'bg-red-100 text-red-700';
  if (status === 'processing') return 'bg-yellow-100 text-yellow-700';
  if (status === 'mixed') return 'bg-orange-100 text-orange-700';
  return 'bg-green-100 text-green-700'; // completed or default
};

const getStatusText = (status: string | undefined) => {
  if (status === 'processing') return 'Running';
  if (status === 'error') return 'Error';
  if (status === 'mixed') return 'Mixed';
  return 'Done';
};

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
              :is="getIconComponent(group.icon, group.type)"
              :class="['h-4 w-4 flex-shrink-0', group.type === 'sub_agent' ? 'text-indigo-600' : 'text-gray-500']"
              aria-hidden="true"
            />
            <span class="font-medium text-gray-700 truncate" :title="group.name">{{ group.name }}</span>
            <!-- Tool Count -->
            <span v-if="group.type === 'tool' && group.count > 1" class="text-xs text-gray-500 whitespace-nowrap">({{ group.count }} calls)</span>
            <!-- Sub-Agent Label -->
            <span v-if="group.type === 'sub_agent'" class="text-xs text-indigo-600 font-medium whitespace-nowrap">(Sub-Agent)</span>
            <!-- *** Display nestedToolCallCount for sub-agents *** -->
            <span v-if="group.type === 'sub_agent' && group.nestedToolCallCount !== undefined && group.nestedToolCallCount > 0"
                  class="text-xs text-gray-500 ml-1">
               ({{ group.nestedToolCallCount }} tool {{ group.nestedToolCallCount === 1 ? 'call' : 'calls' }})
            </span>
          </div>

          <!-- Right Side: Status Indicator -->
          <span :class="['text-xs px-1.5 py-0.5 rounded-full flex items-center space-x-1 flex-shrink-0', getStatusColor(group.status)]">
             <template v-if="group.status === 'processing' || group.status === 'mixed'">
                 <ArrowPathIcon class="h-3 w-3 animate-spin" />
             </template>
             <template v-else-if="group.status === 'error'">
                 <XCircleIcon class="h-3.5 w-3.5" />
             </template>
             <span>
               {{ getStatusText(group.status) }}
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
               <!-- Container for sub-agent intro and timeline -->
               <div class="mb-3 bg-gray-50 p-2 rounded border border-gray-200">
                 <h4 class="text-xs font-semibold text-gray-700 mb-1">Task delegated to {{ group.name }}:</h4>
                 <pre class="text-xs text-gray-600 whitespace-pre-wrap break-words">{{ prettyPrint(group.subAgentCall.arguments) }}</pre>
               </div>
               
               <!-- Sub-agent's content/thoughts -->
               <template v-if="group.subAgentContent">
                 <h4 class="text-xs font-semibold text-gray-700 mb-1">{{ group.name }}'s Thoughts:</h4>
                 <div class="bg-gray-50 p-2 rounded text-xs sub-agent-content">
                   <div v-html="getMarkedContent(group.subAgentContent)" class="whitespace-pre-wrap text-gray-700"></div>
                 </div>
               </template>
               
               <!-- Sub-agent timeline - tool calls from the timeline -->
               <template v-if="subAgentTimelines && subAgentTimelines[group.subAgentCall.tool_call_id] && subAgentTimelines[group.subAgentCall.tool_call_id].length > 0">
                 <h4 class="text-xs font-semibold text-gray-700 mb-1">{{ group.name }}'s Tool Calls:</h4>
                 <!-- Timeline events - show only tools -->
                 <div class="space-y-2">
                   <template v-for="event in subAgentTimelines[group.subAgentCall.tool_call_id].filter(e => e.type === 'tool')" :key="event.id">
                     <!-- Tool events -->
                     <div class="border-l-2 border-indigo-200 pl-2 mb-2 tool-display-content">
                       <h5 class="text-xs font-medium text-gray-700">{{ event.data.name }}</h5>
                       <h6 class="text-xs font-semibold text-gray-500 mb-0.5">Arguments:</h6>
                       <pre class="text-xs bg-gray-50 p-1 rounded">{{ prettyPrint(event.data.arguments) }}</pre>
                       <h6 v-if="event.data.result" class="text-xs font-semibold text-gray-600 mb-0.5 mt-1">Result:</h6>
                       <pre v-if="event.data.result" :class="['text-xs mt-1 p-1.5 rounded border', 
                         event.data.status === 'error' ? 'bg-red-50 border-red-100 text-red-600' : 'bg-white border-gray-100 text-gray-600']">{{ prettyPrint(event.data.result) }}</pre>
                     </div>
                   </template>
                 </div>
               </template>
               <p v-else-if="!group.subAgentContent && (!subAgentTimelines || !subAgentTimelines[group.subAgentCall.tool_call_id])" class="text-xs text-gray-500 italic">
                 [No detailed activity logged for {{ group.name }}]
               </p>
               
               <!-- Final response section - make style consistent -->
               <div class="mt-3 bg-gray-50 p-2 rounded border border-gray-200">
                 <h4 class="text-xs font-semibold text-gray-700 mb-1">Final Response from {{ group.name }}:</h4>
                 <pre class="text-xs text-gray-600 whitespace-pre-wrap break-words">{{ prettyPrint(group.subAgentCall.result) }}</pre>
               </div>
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

/* Add consistent font styling to all components */
.tool-display-content, 
.tool-display-content pre,
.tool-display-content code,
.sub-agent-content {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
  font-size: 0.75rem; /* 12px */
  line-height: 1rem;
}
</style>
