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
  CheckCircleIcon,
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
import { watchEffect } from 'vue'; // We added this for logging

// --- Define TimelineEvent type directly in the script setup ---
type TimelineThoughtEvent = { type: 'thought'; id: string; content: string; status?: 'streaming' | 'completed' };
type TimelineToolEvent = { type: 'tool'; id: string; data: DisplayToolResponse };
type TimelineEvent = TimelineThoughtEvent | TimelineToolEvent;

// --- Props ---
const props = defineProps<{
  groupedToolResponses: GroupedToolResponse[];
  expandedTools: { [key: string]: boolean };
  subAgentTimelines?: Record<string, {
    events: Array<TimelineEvent>; // Changed to a single events array
    status: 'in_progress' | 'completed' | 'error';
  }>;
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
const getToolTypeIcon = (iconName: string | null | undefined, itemType?: 'tool' | 'sub_agent') => {
    // For tool type icons
    switch (iconName) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return RectangleGroupIcon;
        case 'run_soql_query': return BeakerIcon; // Example, assign a specific icon if desired
        default: return BeakerIcon; 
    }
};

const getStatusOrThoughtIcon = (itemType?: 'thought' | 'tool_status', status?: string) => {
    if (itemType === 'thought') return ChatBubbleLeftEllipsisIcon;
    if (itemType === 'tool_status') {
        if (status === 'processing') return ArrowPathIcon;
        if (status === 'error') return XCircleIcon;
        if (status === 'completed') return CheckCircleIcon;
    }
    return BeakerIcon; // Fallback, though ideally this path isn't hit for status/thought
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
const getStatusColor = (status: string | undefined, isNested: boolean = false) => {
  if (status === 'error') return isNested ? 'bg-red-400 text-white' : 'bg-red-100 text-red-700';
  if (status === 'processing') return isNested ? 'bg-yellow-400 text-white' : 'bg-yellow-100 text-yellow-700';
  if (status === 'completed') return isNested ? 'bg-green-400 text-white' : 'bg-green-100 text-green-700';
  if (status === 'mixed') return 'bg-orange-100 text-orange-700';
  return isNested ? 'bg-gray-400 text-white' : 'bg-gray-100 text-gray-700';
};

const getStatusText = (status: string | undefined) => {
  if (status === 'processing') return 'Running';
  if (status === 'error') return 'Error';
  if (status === 'completed') return 'Done';
  if (status === 'mixed') return 'Mixed';
  return status || '';
};

// --- Computed property to get combined timeline events for a sub-agent group ---
const getTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  return props.subAgentTimelines[groupId].events || []; // Directly return the events array
};

// watchEffect(() => {
//   if (props.groupedToolResponses && props.subAgentTimelines) {
//     const subAgentGroup = props.groupedToolResponses.find(g => g.type === 'sub_agent' && g.subAgentCall?.tool_call_id);
//     if (subAgentGroup && subAgentGroup.subAgentCall?.tool_call_id) {
//       const timelineKey = subAgentGroup.subAgentCall.tool_call_id;
//       const timelineArray = getCombinedTimelineEvents(timelineKey); // Use the computed helper
//       console.log(`[ToolDisplay] Combined Timeline for ${subAgentGroup.name} (Key: ${timelineKey}):`, JSON.parse(JSON.stringify(timelineArray || null)));
//       if (timelineArray) {
//         timelineArray.forEach(event => {
//           console.log(`[ToolDisplay Combined Event for ${timelineKey}] type: ${event.type}, id: ${event.id}, data/content:`, JSON.parse(JSON.stringify(event)));
//         });
//       }
//     }
//   }
// });

</script>

<template>
  <!-- Container for all tool groups -->
  <div class="pl-4 pt-2 space-y-1.5">
    <template v-for="group in groupedToolResponses" :key="group.id">
      <!-- Individual Tool Group Card -->
      <div :class="[
          'tool-card bg-white border border-gray-200 rounded-md overflow-hidden',
           // Conditional styling for sub-agents
           { 'border-l-4 border-indigo-300': group.type === 'sub_agent' }
      ]">
        <!-- Tool/Sub-Agent Header Row (Accordion Trigger) -->
        <div
          @click="emit('toggleToolExpansion', group.id)"
          class="tool-header flex items-center justify-between px-3 py-1.5 hover:bg-gray-50 transition-colors duration-150 cursor-pointer"
        >
          <!-- Left Side: Icon, Name, Count/Type -->
          <div class="flex items-center space-x-1.5">
            <component :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" class="h-3.5 w-3.5 text-gray-400 flex-shrink-0"></component>
            <component
              :is="getToolTypeIcon(group.icon, group.type as 'tool' | 'sub_agent' | undefined)"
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
          <span :class="['status-pill text-xs px-1.5 py-0.5 rounded-full flex items-center space-x-1 flex-shrink-0', getStatusColor(group.status)]">
             <component 
                v-if="group.status && ['processing', 'error', 'completed'].includes(group.status)" 
                :is="getStatusOrThoughtIcon('tool_status', group.status)" 
                :class="['h-3 w-3', {'animate-spin': group.status === 'processing'}]" 
             />
             <span v-if="getStatusText(group.status) && group.status !== 'completed'"> <!-- Don't show 'Done' text for group header -->
               {{ getStatusText(group.status) }}
             </span>
          </span>
        </div>

        <!-- Expanded Accordion Content -->
        <Transition name="accordion">
          <div v-if="expandedTools[group.id]" class="tool-content-area border-t border-gray-200 p-3 space-y-3 bg-gray-50/50">
            
            <template v-if="group.type === 'tool'">
                <template v-for="(call, callIndex) in group.calls" :key="call.tool_call_id || `${group.id}_call_${callIndex}`">
                  <div class="pb-2 last:pb-0 border-b border-gray-100 last:border-b-0">
                     <p v-if="group.calls.length > 1" class="tool-content-sub-header">Call {{ callIndex + 1 }}</p>
                     <div v-if="call.arguments && Object.keys(call.arguments).length > 0" class="mb-2">
                       <h6 class="tool-content-header">Arguments:</h6>
                       <div class="relative group/copy">
                         <pre class="tool-data-display">{{ prettyPrint(call.arguments) }}</pre>
                         <button @click="copyToClipboardLocal(prettyPrint(call.arguments))" class="copy-button">
                           <ClipboardDocumentIcon class="h-3.5 w-3.5"/>
                         </button>
                       </div>
                     </div>
                     <div v-else class="mb-2">
                        <h6 class="tool-content-header">Arguments:</h6>
                        <p class="tool-data-display italic">[No arguments provided]</p>
                     </div>
                     <div v-if="call.status && call.status !== 'processing'">
                          <h6 class="tool-content-header" :class="call.status === 'error' ? 'text-red-600' : 'text-gray-600'">
                              {{ call.status === 'error' ? 'Error:' : 'Result:' }}
                          </h6>
                          <div class="relative group/copy">
                            <pre :class="['tool-data-display', call.status === 'error' ? 'tool-error-display' : 'tool-result-display']">{{ prettyPrint(call.result) }}</pre>
                            <button @click="copyToClipboardLocal(prettyPrint(call.result))" class="copy-button">
                               <ClipboardDocumentIcon class="h-3.5 w-3.5"/>
                            </button>
                          </div>
                     </div>
                  </div>
                </template>
             </template>

            <template v-else-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id">
               <div class="mb-3 bg-gray-50 p-2 rounded border border-gray-200">
                 <h4 class="tool-content-header">Task delegated to {{ group.name }}:</h4>
                 <pre class="tool-data-display">{{ prettyPrint(group.subAgentCall.arguments) }}</pre>
               </div>
               
               <template v-if="getTimelineEventsForGroup(group.subAgentCall.tool_call_id).length > 0">
                 <h4 class="tool-content-header mb-1">{{ group.name }}'s Activity:</h4>
                 <div class="space-y-2">
                   <template v-for="event in getTimelineEventsForGroup(group.subAgentCall.tool_call_id)" :key="event.id">
                     <!-- Nested Tool Events -->
                     <div v-if="event.type === 'tool'" class="nested-tool-event border-l-2 border-indigo-200 pl-2 py-1.5 bg-white rounded-r-md shadow-sm">
                       <div class="flex items-center space-x-1.5 mb-1">
                         <component :is="getToolTypeIcon(event.data.icon || event.data.name, 'tool')" class="h-3.5 w-3.5 text-indigo-500 flex-shrink-0" />
                         <h5 class="font-medium text-gray-700">{{ event.data.name }}</h5>
                         <!-- Status Pill for Nested Tool -->
                         <span :class="['status-pill text-xs px-1.5 py-0.5 rounded-full flex items-center space-x-1 flex-shrink-0 ml-auto', getStatusColor(event.data.status, true)]">
                            <component 
                                v-if="event.data.status && ['processing', 'error', 'completed'].includes(event.data.status)" 
                                :is="getStatusOrThoughtIcon('tool_status', event.data.status)" 
                                :class="['h-3 w-3', {'animate-spin': event.data.status === 'processing'}]" 
                            />
                           <span v-if="getStatusText(event.data.status)">
                             {{ getStatusText(event.data.status) }}
                           </span>
                         </span>
                       </div>
                       <div v-if="event.data.arguments && Object.keys(event.data.arguments).length > 0" class="mb-1">
                         <h6 class="tool-content-header">Arguments:</h6>
                         <pre class="tool-data-display nested-args">{{ prettyPrint(event.data.arguments) }}</pre>
                       </div>
                       <div v-if="event.data.result && event.data.status !== 'processing'">
                         <h6 class="tool-content-header" :class="event.data.status === 'error' ? 'text-red-600' : 'text-gray-600'">
                           {{ event.data.status === 'error' ? 'Error:' : 'Result:' }}
                         </h6>
                         <pre :class="['tool-data-display', event.data.status === 'error' ? 'tool-error-display' : 'tool-result-display']">{{ prettyPrint(event.data.result) }}</pre>
                       </div>
                     </div>
                     <!-- Thought Events -->
                     <div v-if="event.type === 'thought'" class="thought-event border-l-2 border-gray-300 pl-2 py-1.5 bg-gray-50/70 rounded-r-md">
                        <div class="flex items-center space-x-1.5 mb-0.5">
                           <component :is="getStatusOrThoughtIcon('thought')" class="h-3.5 w-3.5 text-gray-500 flex-shrink-0" />
                           <h5 class="font-medium text-gray-600">Thought</h5>
                        </div>
                       <div v-html="getMarkedContent(event.content)" class="prose prose-sm prose-chatbot"></div>
                     </div>
                   </template>
                 </div>
               </template>
               <p v-else class="text-xs text-gray-500 italic">
                 [No detailed activity logged for {{ group.name }}]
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
