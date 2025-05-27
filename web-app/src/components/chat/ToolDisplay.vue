<script setup lang="ts">
import { computed, ref } from 'vue';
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
  CommandLineIcon,
  QuestionMarkCircleIcon,
  CpuChipIcon,
  ClipboardDocumentListIcon,
  AcademicCapIcon
} from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid, LightBulbIcon as LightBulbIconSolid } from '@heroicons/vue/24/solid';
// Note: Using AcademicCapIcon as brain icon substitute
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

// --- Local State ---
const expandedReasoningBlocks = ref<{ [key: string]: boolean }>({});
const expandedReflectionBlocks = ref<{ [key: string]: boolean }>({});

// --- Configure marked ---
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
    },
    paragraph(text) {
      // Ensure proper spacing between segments
      return `<p>${text}</p>`;
    }
  }
});

// --- Local Helpers ---
const prettyPrint = props.prettyPrintFn;

// *** Reinstate getMarkedContent function ***
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    // Preprocess content to fix common spacing issues
    // Add spaces before capitalized words that follow lowercase letters without spaces
    const processedContent = content.replace(/([a-z])([A-Z])/g, '$1 $2')
      // Add spaces after punctuation if missing
      .replace(/([.,:;!?])([A-Za-z])/g, '$1 $2')
      // Fix specific patterns like "- Amount" to "- Amount"
      .replace(/(\w)- ([A-Z])/g, '$1 - $2');
    
    return marked(processedContent) as string;
  } catch (e) {
    console.error('[ToolDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};
// *** End reinstate ***

// Helper to determine icon based on group/call
const getToolTypeIcon = (iconName: string | null | undefined, itemType?: 'tool' | 'sub_agent' | 'reasoning' | 'reflection' | 'thought' | 'task') => {
    if (itemType === 'reasoning') return LightBulbIcon;
    if (itemType === 'reflection') return AdjustmentsHorizontalIcon;
    if (itemType === 'thought') return AcademicCapIcon; // Using academic cap as brain icon
    if (itemType === 'task') return ClipboardDocumentListIcon; // Task list icon
    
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
  const reasoningEnd = events.find(e => e.type === 'reasoning_end') as TimelineReasoningEndEvent | undefined;
  
  if (!reasoningStart && reasoningChunks.length === 0 && !reasoningEnd) return null;

  const fullContent = reasoningChunks.map(chunk => chunk.content).join('');
  try {
    const planData = JSON.parse(fullContent);
    if (planData && (typeof planData.thoughts === 'string' || Array.isArray(planData.plan))) {
        return { ...planData, id: reasoningStart?.id || `reasoning_${Date.now()}` };
    }
    return { raw: fullContent || "Processing reasoning...", id: reasoningStart?.id || `reasoning_${Date.now()}` };
  } catch {
    return { raw: fullContent || "Processing reasoning...", id: reasoningStart?.id || `reasoning_${Date.now()}` };
  }
};

// Process reflection events
const getReflectionInfo = (events: TimelineEvent[]) => {
  const reflectionEvents = events.filter(e => 
    ['reflection_start', 'reflection_step', 'reflection_content', 'refinement_start', 'refinement_content', 'refinement_end', 'reflection_end'].includes(e.type)
  );
  
  if (reflectionEvents.length === 0) return null;
  
  const reflectionStart = reflectionEvents.find(e => e.type === 'reflection_start') as TimelineReflectionStartEvent | undefined;
  
  return {
    hasReflection: true,
    events: reflectionEvents,
    id: reflectionStart?.id || `reflection_${Date.now()}`
  };
};

// Format task delegation
const formatTaskDelegation = (args: any): string => {
  if (!args) return '';
  
  // Extract task_description specifically
  if (args.task_description) {
    return args.task_description;
  }
  
  // Fallback to showing all args if no task_description
  return prettyPrint(args);
};

// Parse reasoning content from a single event
const parseReasoningContent = (event: TimelineEvent) => {
  if (event.type !== 'reasoning_chunk') return null;
  
  const content = (event as TimelineReasoningContentEvent).content;
  if (!content) return null;
  
  try {
    const parsed = JSON.parse(content);
    if (parsed && (typeof parsed.thoughts === 'string' || Array.isArray(parsed.plan))) {
      return parsed;
    }
    return null;
  } catch {
    return null;
  }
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

// Helper to check if reasoning content should be shown
const shouldShowReasoningContent = (event: TimelineEvent, events: TimelineEvent[]): boolean => {
  if (event.type !== 'reasoning_chunk') return false;
  
  // Find the most recent reasoning_start event before this chunk
  const eventIndex = events.findIndex(e => e.id === event.id);
  for (let i = eventIndex - 1; i >= 0; i--) {
    if (events[i].type === 'reasoning_start') {
      return expandedReasoningBlocks.value[events[i].id] ?? false;
    }
  }
  return false;
};

// Helper to check if reasoning is expanded
const isReasoningExpanded = (event: TimelineEvent, events: TimelineEvent[]): boolean => {
  return shouldShowReasoningContent(event, events);
};

// Helper to check if reflection content should be shown
const isReflectionExpanded = (event: TimelineEvent, events: TimelineEvent[]): boolean => {
  if (!['reflection_step', 'reflection_content', 'refinement_start', 'refinement_content', 'refinement_end', 'reflection_end'].includes(event.type)) {
    return false;
  }
  
  // Find the most recent reflection_start event before this event
  const eventIndex = events.findIndex(e => e.id === event.id);
  for (let i = eventIndex - 1; i >= 0; i--) {
    if (events[i].type === 'reflection_start') {
      return expandedReflectionBlocks.value[events[i].id] ?? false;
    }
  }
  return false;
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
  <div class="space-y-2">
    <template v-for="group in groupedToolResponses" :key="group.id">
      <!-- Tool/Sub-Agent Card -->
      <div :class="[
          'rounded-lg border transition-all duration-200',
          group.type === 'sub_agent' ? 'border-indigo-200 bg-indigo-50/30' : 'border-gray-200 bg-white'
      ]">
        <!-- Header -->
        <div
          @click="emit('toggleToolExpansion', group.id)"
          class="flex items-center justify-between px-3 py-2 hover:bg-gray-50/50 transition-colors cursor-pointer rounded-t-lg"
        >
          <div class="flex items-center gap-2">
            <component 
              :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" 
              class="h-4 w-4 text-gray-400 transition-transform duration-200"
            />
            <component
              :is="getToolTypeIcon(group.icon || group.name, group.type as 'tool' | 'sub_agent' | undefined)"
              :class="['h-4 w-4', group.type === 'sub_agent' ? 'text-indigo-600' : 'text-gray-600']"
            />
            <span class="font-medium text-gray-900">{{ group.name }}</span>
            <span v-if="group.type === 'tool' && group.count > 1" class="text-xs text-gray-500">({{ group.count }} calls)</span>
            <span v-if="group.type === 'sub_agent'" class="text-xs text-indigo-600 font-medium">(Sub-Agent)</span>
          </div>

          <span :class="['text-xs px-2 py-0.5 rounded-full', getStatusColor(group.status)]">
            <component 
              v-if="group.status" 
              :is="getStatusOrThoughtIcon('tool_status', group.status)" 
              :class="['inline h-3 w-3 mr-1', {'animate-spin': group.status === 'processing'}]" 
            />
            {{ getStatusText(group.status) }}
          </span>
        </div>

        <!-- Expanded Content -->
        <Transition name="accordion">
          <div v-if="expandedTools[group.id]" class="border-t border-gray-100">
            
            <!-- Regular Tool Calls -->
            <template v-if="group.type === 'tool'">
              <div class="p-3 space-y-3">
                <template v-for="(call, callIndex) in group.calls" :key="call.tool_call_id || `${group.id}_call_${callIndex}`">
                  <div v-if="group.calls.length > 1" class="text-xs font-medium text-gray-600 mb-1">
                    Call {{ callIndex + 1 }}
                  </div>
                  
                  <div class="space-y-2">
                    <!-- Arguments -->
                    <div v-if="call.arguments && Object.keys(call.arguments).length > 0">
                      <div class="text-xs font-medium text-gray-600 mb-1">Arguments</div>
                      <pre class="text-xs bg-gray-50 p-2 rounded border border-gray-200 overflow-x-auto">{{ prettyPrint(call.arguments) }}</pre>
                    </div>
                    
                    <!-- Result -->
                    <div v-if="call.status && call.status !== 'processing'">
                      <div :class="['text-xs font-medium mb-1', call.status === 'error' ? 'text-red-600' : 'text-gray-600']">
                        {{ call.status === 'error' ? 'Error' : 'Result' }}
                      </div>
                      <pre :class="[
                        'text-xs p-2 rounded border overflow-x-auto',
                        call.status === 'error' ? 'bg-red-50 border-red-200 text-red-800' : 'bg-emerald-50 border-emerald-200 text-emerald-800'
                      ]">{{ prettyPrint(call.result) }}</pre>
                    </div>
                  </div>
                  
                  <div v-if="callIndex < group.calls.length - 1" class="border-b border-gray-100"></div>
                </template>
              </div>
            </template>

            <!-- Sub-Agent Content -->
            <template v-else-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id">
              <div class="p-3 space-y-3">
                <!-- Task Delegation -->
                <div class="bg-white p-3 rounded-lg border border-indigo-100">
                  <div class="flex items-start gap-2">
                    <component :is="getToolTypeIcon(null, 'task')" class="h-4 w-4 text-indigo-600 mt-0.5 flex-shrink-0" />
                    <div class="flex-1">
                      <div class="text-xs font-medium text-gray-600 mb-1">Task delegated to {{ group.name }}:</div>
                      <div class="text-sm text-gray-800">{{ formatTaskDelegation(group.subAgentCall.arguments) }}</div>
                    </div>
                  </div>
                </div>
                
                <!-- Sub-Agent Activity Timeline -->
                <template v-if="getTimelineEventsForGroup(group.subAgentCall.tool_call_id).length > 0">
                  <div class="text-xs font-medium text-gray-600 mb-2">{{ group.name }}'s Activity:</div>
                  
                  <div class="space-y-2">
                    <!-- Process all timeline events in chronological order -->
                    <template v-for="event in getTimelineEventsForGroup(group.subAgentCall.tool_call_id)" :key="event.id">
                      
                      <!-- Reasoning Start -->
                      <div v-if="event.type === 'reasoning_start'" class="bg-purple-50 rounded-lg border border-purple-200 overflow-hidden">
                        <button 
                          @click="expandedReasoningBlocks[event.id] = !expandedReasoningBlocks[event.id]"
                          class="w-full px-3 py-2 flex items-center gap-2 hover:bg-purple-100/50 transition-colors text-left"
                        >
                          <component 
                            :is="expandedReasoningBlocks[event.id] ? ChevronDownIcon : ChevronRightIcon" 
                            class="h-4 w-4 text-purple-500 flex-shrink-0"
                          />
                          <SparklesIconSolid class="h-4 w-4 text-purple-600" />
                          <span class="text-sm font-medium text-gray-900">Agent Plan</span>
                        </button>
                      </div>

                      <!-- Reasoning Content -->
                      <div v-else-if="event.type === 'reasoning_chunk' && shouldShowReasoningContent(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" 
                           class="bg-purple-50/50 rounded-lg border border-purple-100 overflow-hidden">
                        <Transition name="expand">
                          <div v-if="isReasoningExpanded(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" class="p-3">
                            <div v-if="parseReasoningContent(event)" class="space-y-2 text-sm">
                              <div v-if="parseReasoningContent(event).thoughts">
                                <h4 class="font-semibold text-gray-700 flex items-center gap-1.5">
                                  <LightBulbIcon class="h-4 w-4 text-amber-500" />Reasoning
                                </h4>
                                <p class="mt-1 text-gray-700">{{ parseReasoningContent(event).thoughts }}</p>
                              </div>
                              <div v-if="parseReasoningContent(event).plan">
                                <h4 class="font-semibold text-gray-700 flex items-center gap-1.5">
                                  <DocumentTextIcon class="h-4 w-4 text-blue-500" />Execution Plan
                                </h4>
                                <ol class="list-decimal list-inside space-y-1 mt-1">
                                  <li v-for="(step, i) in parseReasoningContent(event).plan" 
                                      :key="i" class="text-gray-700">{{ step }}</li>
                                </ol>
                              </div>
                            </div>
                            <div v-else v-html="getMarkedContent((event as TimelineReasoningContentEvent).content)" 
                                 class="prose prose-sm max-w-none"></div>
                          </div>
                        </Transition>
                      </div>

                      <!-- Reflection Start -->
                      <div v-else-if="event.type === 'reflection_start'" class="bg-amber-50 rounded-lg border border-amber-200 overflow-hidden">
                        <button 
                          @click="expandedReflectionBlocks[(event as TimelineReflectionStartEvent).id] = !expandedReflectionBlocks[(event as TimelineReflectionStartEvent).id]"
                          class="w-full px-3 py-2 flex items-center gap-2 hover:bg-amber-100/50 transition-colors text-left"
                        >
                          <component 
                            :is="expandedReflectionBlocks[(event as TimelineReflectionStartEvent).id] ? ChevronDownIcon : ChevronRightIcon" 
                            class="h-4 w-4 text-amber-500 flex-shrink-0"
                          />
                          <SparklesIcon class="h-4 w-4 text-amber-600" />
                          <span class="text-sm font-medium text-gray-900">
                            Self-Reflection
                            <span v-if="(event as TimelineReflectionStartEvent).attempt" class="text-xs text-gray-600 ml-1">
                              (Attempt {{ (event as TimelineReflectionStartEvent).attempt }})
                            </span>
                          </span>
                        </button>
                      </div>

                      <!-- Reflection Step (Assessment) - show only if parent reflection is expanded -->
                      <div v-else-if="event.type === 'reflection_step' && isReflectionExpanded(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" 
                           class="bg-amber-50/50 rounded-lg border border-amber-100 overflow-hidden">
                        <Transition name="expand">
                          <div class="p-3">
                            <div class="flex items-start gap-2 text-sm">
                              <AdjustmentsHorizontalIcon class="h-4 w-4 text-amber-600 mt-0.5 flex-shrink-0" />
                              <div>
                                <span class="text-gray-700">{{ (event as TimelineReflectionStepEvent).summary || 'Assessment' }}</span>
                                <span v-if="(event as TimelineReflectionStepEvent).is_adequate !== undefined" 
                                      :class="['ml-2 text-xs px-2 py-0.5 rounded-full font-medium', 
                                        (event as TimelineReflectionStepEvent).is_adequate ? 'bg-green-100 text-green-700' : 'bg-red-100 text-red-700']">
                                  {{ (event as TimelineReflectionStepEvent).is_adequate ? 'Adequate' : 'Needs Refinement' }}
                                </span>
                              </div>
                            </div>
                          </div>
                        </Transition>
                      </div>

                      <!-- Refinement Start -->
                      <div v-else-if="event.type === 'refinement_start' && isReflectionExpanded(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" class="bg-amber-50/50 rounded-lg border border-amber-100 p-2">
                        <div class="flex items-center gap-2 text-sm text-gray-700">
                          <DocumentTextIcon class="h-4 w-4 text-blue-600 flex-shrink-0" />
                          <span>Refining response...</span>
                        </div>
                      </div>

                      <!-- Refinement/Reflection Content -->
                      <div v-else-if="(event.type === 'reflection_content' || event.type === 'refinement_content') && isReflectionExpanded(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" 
                           class="bg-amber-50/50 rounded-lg border border-amber-100 p-3">
                        <div v-html="getMarkedContent((event as TimelineReflectionContentEvent | TimelineRefinementContentEvent).content)" 
                             class="prose prose-sm max-w-none"></div>
                      </div>

                      <!-- Refinement End -->
                      <div v-else-if="event.type === 'refinement_end' && isReflectionExpanded(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" class="bg-amber-50/50 rounded-lg border border-amber-100 p-2">
                        <div class="flex items-center gap-2 text-sm text-gray-700">
                          <CheckCircleIcon class="h-4 w-4 text-green-600 flex-shrink-0" />
                          <span>Refinement complete.</span>
                        </div>
                      </div>

                      <!-- Reflection End -->
                      <div v-else-if="event.type === 'reflection_end' && isReflectionExpanded(event, getTimelineEventsForGroup(group.subAgentCall.tool_call_id))" class="bg-amber-50/50 rounded-lg border border-amber-100 p-2">
                        <div class="flex items-center gap-2 text-sm text-gray-700">
                          <CheckCircleIcon class="h-4 w-4 text-green-600 flex-shrink-0" />
                          <span>Reflection {{ (event as TimelineReflectionEndEvent).status || 'completed' }}.</span>
                        </div>
                      </div>
                        
                      <!-- Tool Events -->
                      <div v-else-if="event.type === 'tool'" class="bg-white rounded-lg border border-gray-200 p-3">
                        <div class="flex items-center justify-between mb-2">
                          <div class="flex items-center gap-2">
                            <component :is="getToolTypeIcon(event.data.icon || event.data.name, 'tool')" class="h-4 w-4 text-gray-600" />
                            <span class="text-sm font-medium text-gray-900">{{ event.data.name }}</span>
                          </div>
                          <span :class="['text-xs px-2 py-0.5 rounded-full', getStatusColor(event.data.status)]">
                            {{ getStatusText(event.data.status) }}
                          </span>
                        </div>
                        
                        <div class="space-y-2">
                          <div v-if="event.data.arguments && Object.keys(event.data.arguments).length > 0">
                            <div class="text-xs text-gray-600 mb-1">Arguments</div>
                            <pre class="text-xs bg-gray-50 p-2 rounded border border-gray-200 overflow-x-auto">{{ prettyPrint(event.data.arguments) }}</pre>
                          </div>
                          
                          <div v-if="event.data.result && event.data.status !== 'processing'">
                            <div :class="['text-xs mb-1', event.data.status === 'error' ? 'text-red-600' : 'text-gray-600']">
                              {{ event.data.status === 'error' ? 'Error' : 'Result' }}
                            </div>
                            <pre :class="[
                              'text-xs p-2 rounded border overflow-x-auto',
                              event.data.status === 'error' ? 'bg-red-50 border-red-200 text-red-800' : 'bg-emerald-50 border-emerald-200 text-emerald-800'
                            ]">{{ prettyPrint(event.data.result) }}</pre>
                          </div>
                        </div>
                      </div>
                      
                      <!-- Thought Events -->
                      <div v-else-if="event.type === 'thought'" class="bg-gray-50 rounded-lg p-3">
                        <div class="flex items-start gap-2">
                          <component :is="getToolTypeIcon(null, 'thought')" class="h-4 w-4 text-gray-600 mt-0.5 flex-shrink-0" />
                          <div class="flex-1">
                            <div class="text-xs font-medium text-gray-600 mb-1">Thought</div>
                            <div v-html="getMarkedContent(event.content)" class="prose prose-sm max-w-none"></div>
                          </div>
                        </div>
                      </div>
                      
                    </template>
                  </div>
                </template>
                
                <!-- Sub-agent final result if no timeline -->
                <div v-else-if="group.subAgentCall.status === 'completed' && group.subAgentCall.result" 
                     class="bg-emerald-50 p-3 rounded-lg border border-emerald-200">
                  <div class="text-xs font-medium text-emerald-700 mb-1">Result</div>
                  <pre class="text-xs text-emerald-800 overflow-x-auto">{{ prettyPrint(group.subAgentCall.result) }}</pre>
                </div>
                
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
  transition: all 0.2s ease-out;
  max-height: 2000px;
  overflow: hidden;
}

.accordion-enter-from,
.accordion-leave-to {
  opacity: 0;
  max-height: 0;
  padding-top: 0;
  padding-bottom: 0;
}

.plan-expand-enter-active,
.plan-expand-leave-active {
  transition: all 0.2s ease-out;
  max-height: 1000px;
  overflow: hidden;
}

.plan-expand-enter-from,
.plan-expand-leave-to {
  opacity: 0;
  max-height: 0;
  padding-top: 0;
  padding-bottom: 0;
}

.expand-enter-active,
.expand-leave-active {
  transition: all 0.2s ease-out;
  overflow: hidden;
}

.expand-enter-from,
.expand-leave-to {
  opacity: 0;
  max-height: 0;
}

/* Scoped prose styles if needed specifically here */
.prose {
  max-width: none;
  white-space: normal;
}
.prose :deep(p) {
  margin-top: 0.5em;
  margin-bottom: 0.5em;
  white-space: pre-wrap;
  word-break: break-word;
}
.prose :deep(pre) {
  background-color: #f8f9fa;
  padding: 0.75rem;
  margin: 0.5rem 0;
  border-radius: 0.375rem;
  overflow-x: auto;
  white-space: pre;
}
.prose :deep(code) {
  background-color: #f3f4f6;
  padding: 0.125rem 0.25rem;
  border-radius: 0.25rem;
  font-size: 0.875em;
  white-space: pre-wrap;
}
.prose :deep(ul), .prose :deep(ol) {
  margin-top: 0.5em;
  margin-bottom: 0.5em;
  padding-left: 1.5em;
}
.prose :deep(li) {
  margin-top: 0.25em;
  margin-bottom: 0.25em;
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

/* Custom scrollbar styles */
.custom-scrollbar::-webkit-scrollbar { 
  width: 6px; 
  height: 6px; 
}

.custom-scrollbar::-webkit-scrollbar-track { 
  @apply bg-gray-100 rounded-full; 
}

.custom-scrollbar::-webkit-scrollbar-thumb { 
  @apply bg-gray-300 rounded-full; 
}

.custom-scrollbar::-webkit-scrollbar-thumb:hover { 
  @apply bg-gray-400; 
}
</style>
