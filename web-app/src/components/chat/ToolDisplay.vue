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
  ChatBubbleLeftEllipsisIcon, // For thoughts/content from sub-agent
  LightBulbIcon,
  SparklesIcon,
  DocumentTextIcon,
  AdjustmentsHorizontalIcon,
  CommandLineIcon
} from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid, LightBulbIcon as LightBulbIconSolid } from '@heroicons/vue/24/solid';
// *** Need marked and hljs if using getMarkedContent locally ***
import { marked } from 'marked';
import hljs from 'highlight.js';
// Only import TimelineEvent if specific subtypes are not needed for casting in script logic
import type { 
  TimelineEvent, 
  TimelineReasoningContentEvent, 
  TimelineThoughtEvent, 
  TimelineReflectionContentEvent, 
  TimelineReflectionStepEvent, 
  TimelineReflectionEndEvent, 
  TimelineReflectionStartEvent,
  TimelineRefinementStartEvent, // Make sure these are exported from useToolStateandLogic if used here
  TimelineRefinementContentEvent,
  TimelineRefinementEndEvent,
  TimelineReasoningStartEvent,
  TimelineReasoningEndEvent,
  TimelineToolEvent
} from './composables/useToolStateandLogic'; 

// --- Props ---
const props = defineProps<{
  groupedToolResponses: GroupedToolResponse[];
  expandedTools: { [key: string]: boolean };
  subAgentTimelines?: Record<string, {
    events: Array<TimelineEvent>; // Now uses the imported TimelineEvent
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
      const validLanguage = language && hljs.getLanguage(language);
      const highlightedCode = validLanguage
        ? hljs.highlight(code, { language, ignoreIllegals: true }).value
        : hljs.highlightAuto(code).value;
      return `<pre class="overflow-x-auto custom-scrollbar"><code class="hljs language-${validLanguage ? language : 'plaintext'}">${highlightedCode}</code></pre>`;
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
    return marked(content) as string;
  } catch (e) {
    console.error('[ToolDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};
// *** End reinstate ***

// Helper to determine icon based on group/call
const getToolTypeIcon = (iconName: string | null | undefined, itemType?: 'tool' | 'sub_agent' | 'reasoning' | 'reflection') => {
    if (itemType === 'reasoning') return LightBulbIcon;
    if (itemType === 'reflection') return AdjustmentsHorizontalIcon;
    
    // For tool type icons
    switch (iconName?.toLowerCase()) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return RectangleGroupIcon;
        case 'run_soql_query': return CommandLineIcon; // Example, assign a specific icon if desired
        case 'salesforceagent': return CloudIcon; // For SalesforceAgent
        default: return BeakerIcon; 
    }
};

const getStatusOrThoughtIcon = (itemType?: 'thought' | 'tool_status' | 'reasoning' | 'reflection' | 'assessment' | 'refinement_start' | 'refinement_end' | 'reflection_end_status', status?: string) => {
    if (itemType === 'thought') return ChatBubbleLeftEllipsisIcon;
    if (itemType === 'reasoning') return LightBulbIconSolid;
    if (itemType === 'reflection') return SparklesIconSolid;
    if (itemType === 'assessment') return AdjustmentsHorizontalIcon;
    if (itemType === 'refinement_start') return DocumentTextIcon;
    if (itemType === 'refinement_end' || itemType === 'reflection_end_status') return CheckCircleIcon;
    if (itemType === 'tool_status') {
        if (status === 'processing') return ArrowPathIcon;
        if (status === 'error') return XCircleIcon;
        if (status === 'completed') return CheckCircleIcon;
    }
    return BeakerIcon; // Fallback, though ideally this path isn't hit for status/thought
};

// Constants (if needed, e.g., for retry logic display)
// Removed MAX_RETRIES as it's not used here

// Helper to safely get tool_activity data
const getToolDataFromTimelineEvent = (timelineEventData: any): DisplayToolResponse | null => {
    // Check for essential properties of a DisplayToolResponse-like object
    if (timelineEventData && typeof timelineEventData === 'object' && 'name' in timelineEventData && 'status' in timelineEventData) {
        return timelineEventData as DisplayToolResponse;
    }
    // console.warn("[ToolDisplay] Timeline event data does not conform to DisplayToolResponse structure", timelineEventData);
    return null;
}

// Helper for status color and text (copied from your provided file but ensure they exist)
const getStatusColor = (status: string | undefined, isNested: boolean = false) => {
  const baseClasses = 'border';
  if (status === 'error') return `${baseClasses} ${isNested ? 'bg-red-500 text-white border-red-600' : 'bg-red-50 text-red-700 border-red-200'}`;
  if (status === 'processing') return `${baseClasses} ${isNested ? 'bg-amber-500 text-white border-amber-600' : 'bg-amber-50 text-amber-700 border-amber-200'}`;
  if (status === 'completed') return `${baseClasses} ${isNested ? 'bg-emerald-500 text-white border-emerald-600' : 'bg-emerald-50 text-emerald-700 border-emerald-200'}`;
  if (status === 'mixed') return `${baseClasses} bg-orange-50 text-orange-700 border-orange-200`;
  return `${baseClasses} ${isNested ? 'bg-gray-400 text-white border-gray-500' : 'bg-gray-50 text-gray-700 border-gray-200'}`;
};

const getStatusText = (status: string | undefined) => {
  if (status === 'processing') return 'Running';
  if (status === 'error') return 'Error';
  if (status === 'completed') return 'Done';
  if (status === 'mixed') return 'Mixed';
  return status ? status.charAt(0).toUpperCase() + status.slice(1) : ''; // Capitalize status if unknown
};

// --- Computed property to get combined timeline events for a sub-agent group ---
const getTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  return props.subAgentTimelines[groupId].events || []; // Directly return the events array
};

// Process reasoning chunks into a plan object
const getReasoningPlan = (events: TimelineEvent[]) => {
  const reasoningStart = events.find(e => e.type === 'reasoning_start') as TimelineReasoningStartEvent | undefined;
  const reasoningChunks = events.filter(e => e.type === 'reasoning_chunk') as TimelineReasoningContentEvent[];
  
  if (!reasoningStart && reasoningChunks.length === 0) return null;

  const fullContent = reasoningChunks.map(chunk => chunk.content).join('');
  try {
    const planData = JSON.parse(fullContent);
    if (planData && (typeof planData.thoughts === 'string' || Array.isArray(planData.plan))) {
        return planData;
    }
    return { raw: fullContent || "Processing reasoning..." }; // If JSON but not expected structure
  } catch {
    return { raw: fullContent || "Processing reasoning..." }; // Not JSON or empty
  }
};

// Process reflection events
const getReflectionInfo = (events: TimelineEvent[]) => {
  const reflectionEvents = events.filter(e => 
    ['reflection_start', 'reflection_step', 'reflection_content', 'reflection_end'].includes(e.type)
  );
  
  if (reflectionEvents.length === 0) return null;
  
  return {
    hasReflection: true,
    events: reflectionEvents as (TimelineReflectionStartEvent | TimelineReflectionStepEvent | TimelineReflectionContentEvent | TimelineReflectionEndEvent)[] // Added cast for clarity
  };
};

// Format plan display
const formatPlanDisplay = (plan: { thoughts?: string; plan?: string[]; raw?: string } | null) => {
  if (!plan) return "";
  if (plan.raw) return getMarkedContent(plan.raw); // Render raw content as markdown

  const parts = [];
  if (plan.thoughts) {
    parts.push(`**Reasoning:**\n${plan.thoughts}`);
  }
  if (plan.plan && Array.isArray(plan.plan)) {
    parts.push(`**Plan:**\n${plan.plan.map((step, i) => `${i + 1}. ${step}`).join('\n')}`);
  }
  return getMarkedContent(parts.join('\n\n'));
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
              :is="getToolTypeIcon(group.icon || group.name, group.type as 'tool' | 'sub_agent' | undefined)"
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
