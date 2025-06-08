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
  AcademicCapIcon,
  WrenchScrewdriverIcon,
  ExclamationTriangleIcon,
  MagnifyingGlassIcon,
  ClockIcon
} from '@heroicons/vue/24/outline';
import { SparklesIcon as SparklesIconSolid, LightBulbIcon as LightBulbIconSolid } from '@heroicons/vue/24/solid';
// Import the new AgentTimelineDisplay component
import AgentTimelineDisplay from './AgentTimelineDisplay.vue';
// Import the new ToolProgressDisplay component
import ToolProgressDisplay from './ToolProgressDisplay.vue';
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
  TimelineToolEvent,
  TimelinePlanningStartEvent,
  TimelinePlanningContentEvent,
  TimelinePlanningEndEvent
  // We no longer need PlanResult, ThinkingResult, ReflectionResult, CognitivePhaseError here
  // as they are handled by AgentTimelineDisplay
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
// These are no longer needed here as AgentTimelineDisplay handles its internal expansion states
// const expandedReasoningBlocks = ref<{ [key: string]: boolean }>({});
// const expandedReflectionBlocks = ref<{ [key: string]: boolean }>({});
// const expandedSubAgentSections = ref<{ [key: string]: boolean }>({});

// --- Local Functions ---
const toggleProgressExpansion = (tool: any) => {
  if (tool.progress) {
    tool.progress.is_expanded = !tool.progress.is_expanded;
  }
};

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
      return `<pre class="bg-gray-100 p-3 rounded text-sm"><code>${highlightedCode}</code></pre>`;
    }
  }
});

// --- Local Helpers ---
const prettyPrint = props.prettyPrintFn;

// *** Reinstate getMarkedContent function ***
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[ToolDisplay] Error rendering markdown:', e);
    return `<p class="text-gray-800">Error rendering content.</p>`;
  }
};
// *** End reinstate ***

// Helper to determine icon based on group/call
const getToolTypeIcon = (iconName: string | null | undefined, itemType?: 'tool' | 'sub_agent' | 'reasoning' | 'reflection' | 'sub_agent_log' | 'task') => {
    if (itemType === 'reasoning') return LightBulbIcon;
    if (itemType === 'reflection') return AdjustmentsHorizontalIcon;
    if (itemType === 'sub_agent_log') return ChatBubbleLeftEllipsisIcon;
    if (itemType === 'task') return ClipboardDocumentListIcon;
    
    // For tool type icons
    switch (iconName?.toLowerCase()) {
        case 'calculator': return CalculatorIcon;
        case 'weather': return CloudIcon;
        case 'sub_agent_icon': return CpuChipIcon; // Better icon for sub-agent delegation
        case 'salesforceagent': return CloudIcon; // For SalesforceAgent
        case 'run_soql_query': return CommandLineIcon; // Example, assign a specific icon if desired
        // Add more specific agent icons
        case 'masteragent': return CpuChipIcon;
        default: 
            // For unknown sub-agents, use a delegation icon instead of generic tool icon
            if (iconName && (iconName.toLowerCase().includes('agent') || iconName.toLowerCase().includes('subagent'))) {
                return CpuChipIcon; // CPU chip represents AI agent processing
            }
            return BeakerIcon; 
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

// Helper to safely get tool_activity data
const getToolDataFromTimelineEvent = (timelineEventData: any): DisplayToolResponse | null => {
    // Check for essential properties of a DisplayToolResponse-like object
    if (timelineEventData && typeof timelineEventData === 'object' && 'name' in timelineEventData && 'status' in timelineEventData) {
        return timelineEventData as DisplayToolResponse;
    }
    // console.warn("[ToolDisplay] Timeline event data does not conform to DisplayToolResponse structure", timelineEventData);
    return null;
}

// Enhanced helper for status color and text with modern design
const getStatusColor = (status: string | undefined, isNested: boolean = false) => {
  const baseClasses = 'border transition-all duration-200';
  if (status === 'error') return `${baseClasses} ${isNested ? 'bg-red-500 text-gray-50 border-red-600 shadow-lg' : 'bg-red-50 text-gray-900 border-red-200 hover:border-red-300'}`;
  if (status === 'processing') return `${baseClasses} ${isNested ? 'bg-blue-500 text-gray-50 border-blue-600 shadow-lg' : 'bg-blue-50 text-blue-700 border-blue-200 hover:border-blue-300'}`;
  if (status === 'completed') return `${baseClasses} ${isNested ? 'bg-emerald-500 text-gray-50 border-emerald-600 shadow-lg' : 'bg-emerald-50 text-emerald-700 border-emerald-200 hover:border-emerald-300'}`;
  if (status === 'mixed') return `${baseClasses} bg-orange-50 text-orange-700 border-orange-200 hover:border-orange-300`;
  return `${baseClasses} ${isNested ? 'bg-gray-400 text-gray-50 border-gray-500 shadow-lg' : 'bg-gray-50 text-gray-700 border-gray-200 hover:border-gray-300'}`;
};

const getStatusText = (status: string | undefined) => {
  if (status === 'completed') return 'Done';
  if (status === 'error') return 'Error';
  if (status === 'processing') return 'Running';
  return 'Tool';
};

const getToolEmoji = (toolName: string) => {
  // No emojis - clean professional display
  return '';
};

const isProcessing = (status: string | undefined) => status === 'processing';

// --- Computed property to get combined timeline events for a sub-agent group ---
const getTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  return props.subAgentTimelines[groupId].events || []; // Directly return the events array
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

// PARSING HELPERS (getParsedPlanForEvent, getParsedReasoningForEvent, getParsedReflectionForEvent)
// ARE NOW IN AgentTimelineDisplay.vue AND SHOULD BE REMOVED FROM HERE.

// Enhanced status indicators with modern design
const getStatusIcon = (status: string | undefined) => {
  if (status === 'completed') return CheckCircleIcon;
  if (status === 'error') return XCircleIcon;
  return WrenchScrewdriverIcon;
};

// Clean JSON formatter without special styling
const formatResult = (result: any): string => {
  if (!result) return 'No result';
  
  if (typeof result === 'string') {
    // Try to parse as JSON first for formatting
    try {
      const parsed = JSON.parse(result);
      return JSON.stringify(parsed, null, 2);
    } catch {
      // If not JSON, return as-is
      return result;
    }
  } else if (typeof result === 'object') {
    // For objects, stringify with proper formatting
    try {
      return JSON.stringify(result, null, 2);
    } catch {
      return String(result);
    }
  } else {
    return String(result);
  }
};

// --- Filtered timeline events (remove unnecessary start/end blocks) ---
// This is used to feed events to AgentTimelineDisplay.vue
const getFilteredTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  // Return the events exactly as recorded – they are already being pushed in arrival (timestamp) order
  // Any necessary chronological sorting should be handled at the point of insertion (updateSubAgentContent)
  return props.subAgentTimelines[groupId].events;
};

</script>

<template>
  <!-- Enhanced ChatGPT-inspired tool display -->
  <div class="space-y-3 font-sans">
    <template v-for="group in groupedToolResponses" :key="group.id">
      <div class="bg-white rounded-xl border border-gray-200 shadow-sm hover:shadow-md transition-all duration-150 overflow-hidden group/tool">
        
        <!-- Enhanced Tool header -->
        <button
          @click="emit('toggleToolExpansion', group.id)"
          class="w-full flex items-center justify-between p-4 text-left hover:bg-gradient-to-r hover:from-gray-50 hover:to-gray-100 transition-all duration-150 group/header"
        >
          <div class="flex items-center space-x-3 flex-1">
            <!-- Tool Icon -->
            <div class="flex-shrink-0">
              <component 
                :is="getStatusIcon(group.status)" 
                class="h-5 w-5 text-gray-500 transition-all duration-150 group-hover/header:scale-110" 
              />
            </div>
            
            <!-- Tool Information -->
            <div class="flex-1 min-w-0 flex items-center space-x-3">
              <span class="text-sm font-semibold text-gray-900 group-hover/header:text-gray-700 transition-colors truncate">
                {{ group.name || 'Tool' }}
              </span>
              
              <!-- Call count badge for multiple calls -->
              <span v-if="group.type === 'tool' && group.calls.length > 1" 
                    class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-blue-100 text-gray-800 border border-blue-200">
                {{ group.calls.length }} calls
              </span>
              
              <!-- Status Badge -->
              <span class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium transition-all duration-200 flex-shrink-0"
                    :class="{
                      'bg-emerald-100 text-gray-800 border border-emerald-200': group.status === 'completed',
                      'bg-red-100 text-gray-800 border border-red-200': group.status === 'error',
                      'bg-blue-100 text-gray-800 border border-blue-200': group.status === 'processing',
                      'bg-gray-100 text-gray-800 border border-gray-200': !group.status
                    }">
                {{ getStatusText(group.status) }}<span v-if="isProcessing(group.status)" class="animated-ellipsis"></span>
              </span>
            </div>
          </div>
          
          <!-- Enhanced expand/collapse arrow -->
          <component 
            :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" 
            class="h-5 w-5 text-gray-400 transition-all duration-150 group-hover/header:text-gray-600 group-hover/header:scale-110" 
          />
        </button>

        <!-- Enhanced Tool details - collapsible -->
        <div v-if="expandedTools[group.id]" class="border-t border-gray-100 bg-gradient-to-br from-gray-50 to-white">
          
          <!-- Sub-agent timeline content -->
          <div v-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id" class="p-4">
            <!-- Enhanced Master agent's request to the sub-agent -->
             <div v-if="group.subAgentCall?.arguments" class="bg-gradient-to-r from-blue-50 to-indigo-50 rounded-xl p-4 border border-blue-200 mb-4 group/request">
                <div class="flex items-center gap-3 mb-3">
                  <div class="p-2 bg-blue-100 rounded-lg">
                    <svg class="h-4 w-4 text-blue-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                            d="M17 8l4 4m0 0l-4 4m4-4H3" />
                    </svg>
                  </div>
                                     <div class="flex items-center space-x-2">
                     <span class="text-sm font-semibold text-blue-700">Request to {{ group.name }}</span>
                   </div>
                </div>
                <div class="text-sm text-blue-900 bg-white/70 rounded-lg p-3 break-words">
                  <div class="mb-2 leading-relaxed">{{ group.subAgentCall.arguments.message || 'Request content' }}</div>
                                     <div v-if="group.subAgentCall.arguments.additional_context" class="text-xs text-blue-700 pt-3 border-t border-blue-200/50">
                     <span class="font-medium">Additional Context:</span> {{ group.subAgentCall.arguments.additional_context }}
                   </div>
                </div>
              </div>
            
            <!-- Sub-agent timeline events -->
            <AgentTimelineDisplay 
              v-if="group.subAgentCall?.tool_call_id && props.subAgentTimelines && props.subAgentTimelines[group.subAgentCall.tool_call_id]"
              :timelineEvents="getFilteredTimelineEventsForGroup(group.subAgentCall.tool_call_id)"
              :subAgentTimelines="props.subAgentTimelines || {}" 
              :parentGroupId="group.subAgentCall.tool_call_id"
              :nestingLevel="0"
            />
             <div v-else-if="group.subAgentCall?.tool_call_id && props.subAgentTimelines && !props.subAgentTimelines[group.subAgentCall.tool_call_id]" 
                  class="text-center py-8 text-gray-500 text-sm">
                  <div class="animate-pulse">
                    <ClockIcon class="h-8 w-8 mx-auto mb-2 text-gray-300" />
                    <div class="italic">Loading execution details for {{ group.name }}...</div>
                  </div>
            </div>
            <div v-else class="text-center py-8 text-gray-500 text-sm">
                <ExclamationTriangleIcon class="h-8 w-8 mx-auto mb-2 text-gray-300" />
                <div class="italic">No execution details available for {{ group.name }}.</div>
            </div>
          </div>
          
          <!-- Enhanced Regular tool execution details -->
          <div v-if="group.type === 'tool'" class="p-4">
            <!-- Single call - enhanced display -->
            <template v-if="group.calls.length === 1">
              <template v-for="tool in group.calls" :key="tool.execution_id">
                <div class="space-y-4">
                  
                  <!-- Enhanced Arguments -->
                  <div v-if="tool.arguments && Object.keys(tool.arguments).length > 0" 
                       class="bg-white rounded-xl border border-gray-200 overflow-hidden">
                    <div class="bg-gradient-to-r from-gray-50 to-gray-100 px-4 py-2 border-b border-gray-200">
                      <div class="flex items-center space-x-2">
                        <span class="text-xs font-semibold text-gray-700 uppercase tracking-wide">Arguments</span>
                      </div>
                    </div>
                    <div class="p-4">
                      <pre class="text-sm font-mono text-gray-700 whitespace-pre-wrap break-words bg-gray-50 rounded-lg p-3 border border-gray-200">{{ JSON.stringify(tool.arguments, null, 2) }}</pre>
                    </div>
                  </div>
                  
                  <!-- Tool Progress Display (chronologically positioned) -->
                  <ToolProgressDisplay 
                    v-if="tool.progress && tool.progress.phases.length > 0"
                    :progress="tool.progress"
                    :tool-name="tool.name"
                    @toggle-expansion="toggleProgressExpansion(tool)"
                  />

                  <!-- Enhanced Result with JSON formatting and scroll -->
                  <div v-if="tool.result !== undefined && tool.result !== null" 
                       class="bg-white rounded-xl border border-gray-200 overflow-hidden">
                    <div class="bg-gradient-to-r from-emerald-50 to-green-50 px-4 py-2 border-b border-emerald-200">
                      <div class="flex items-center space-x-2">
                        <span class="text-xs font-semibold text-emerald-700 uppercase tracking-wide">Result</span>
                      </div>
                    </div>
                    <div class="p-4">
                      <div v-if="typeof tool.result === 'string'" class="text-sm text-gray-800 p-3 rounded-lg border bg-gray-50 border-gray-200">
                        <span v-if="tool.result === 'Processing...'" class="text-gray-700">
                          Processing<span class="animated-ellipsis"></span>
                        </span>
                        <div v-else class="whitespace-pre-wrap break-words">
                          {{ tool.result }}
                        </div>
                      </div>
                      <div v-else class="p-3 rounded-lg border bg-gray-50 border-gray-200 max-h-96 overflow-y-auto">
                        <pre class="text-sm text-gray-700 whitespace-pre-wrap break-words font-mono">{{ formatResult(tool.result) }}</pre>
                      </div>
                    </div>
                  </div>

                  <!-- Enhanced Error -->
                  <div v-if="tool.error" 
                       class="bg-white rounded-xl border border-red-200 overflow-hidden">
                    <div class="bg-gradient-to-r from-red-50 to-pink-50 px-4 py-2 border-b border-red-200">
                      <div class="flex items-center space-x-2">
                        <span class="text-xs font-semibold text-gray-900 uppercase tracking-wide">Error</span>
                      </div>
                    </div>
                    <div class="p-4">
                      <div class="bg-red-50 rounded-lg p-3 border border-red-200 text-sm text-gray-900">
                        {{ typeof tool.error === 'string' ? tool.error : JSON.stringify(tool.error) }}
                      </div>
                    </div>
                  </div>
                  
                </div>
              </template>
            </template>
            
            <!-- Multiple calls - enhanced card display -->
            <template v-else>
              <div class="space-y-4">
                <template v-for="(tool, index) in group.calls" :key="tool.execution_id">
                  
                  <!-- Enhanced Individual call card -->
                  <div class="bg-white rounded-xl border border-gray-200 overflow-hidden transition-all duration-150 group/call">
                    <!-- Enhanced Call header -->
                    <div class="bg-gradient-to-r from-gray-50 to-gray-100 px-4 py-3 border-b border-gray-200">
                      <div class="flex items-center justify-between">
                                                 <div class="flex items-center space-x-3">
                           <span class="text-sm font-semibold text-gray-700">Call {{ index + 1 }}</span>
                           <component 
                             :is="getStatusIcon(tool.status)" 
                             class="h-4 w-4 transition-all duration-200"
                             :class="{
                               'text-emerald-600': tool.status === 'completed',
                               'text-gray-800': tool.status === 'error',
                               'text-blue-600': tool.status === 'processing',
                               'text-gray-400': !tool.status
                             }"
                           />
                         </div>
                        <span class="text-xs font-medium px-2 py-0.5 rounded-full transition-all duration-200"
                              :class="{
                                'bg-emerald-100 text-gray-800': tool.status === 'completed',
                                'bg-red-100 text-gray-800': tool.status === 'error',
                                'bg-blue-100 text-gray-800': tool.status === 'processing',
                                'bg-gray-100 text-gray-800': !tool.status
                              }">
                          {{ getStatusText(tool.status) }}<span v-if="isProcessing(tool.status)" class="animated-ellipsis"></span>
                        </span>
                      </div>
                    </div>
                    
                                         <!-- Enhanced Call content -->
                     <div class="p-4 space-y-4">
                       
                       <!-- Arguments -->
                       <div v-if="tool.arguments && Object.keys(tool.arguments).length > 0">
                         <div class="text-xs font-semibold text-gray-600 mb-2">
                           Arguments
                         </div>
                         <div class="bg-gray-50 rounded-lg p-3 border border-gray-200">
                           <pre class="text-sm font-mono text-gray-700 whitespace-pre-wrap break-words">{{ JSON.stringify(tool.arguments, null, 2) }}</pre>
                         </div>
                       </div>
                       
                       <!-- Tool Progress Display (chronologically positioned) -->
                       <ToolProgressDisplay 
                         v-if="tool.progress && tool.progress.phases.length > 0"
                         :progress="tool.progress"
                         :tool-name="tool.name"
                         @toggle-expansion="toggleProgressExpansion(tool)"
                       />

                       <!-- Result with JSON formatting and scroll -->
                      <div v-if="tool.result !== undefined && tool.result !== null">
                        <div class="text-xs font-semibold text-gray-600 mb-2">
                           Result
                         </div>
                        <div v-if="typeof tool.result === 'string'" class="text-sm text-gray-800 p-3 rounded-lg border bg-gray-50 border-gray-200">
                           <span v-if="tool.result === 'Processing...'" class="text-gray-700">
                             Processing<span class="animated-ellipsis"></span>
                           </span>
                           <div v-else class="whitespace-pre-wrap break-words">
                             {{ tool.result }}
                           </div>
                        </div>
                        <div v-else class="p-3 rounded-lg border bg-gray-50 border-gray-200 max-h-96 overflow-y-auto">
                          <pre class="text-sm text-gray-700 whitespace-pre-wrap break-words font-mono">{{ formatResult(tool.result) }}</pre>
                        </div>
                      </div>
                      
                      <!-- Error -->
                      <div v-if="tool.error">
                                                 <div class="text-xs font-semibold text-gray-900 mb-2">
                           Error
                         </div>
                        <div class="bg-red-50 border border-red-200 rounded-lg p-3 text-sm text-gray-900">
                          {{ typeof tool.error === 'string' ? tool.error : JSON.stringify(tool.error) }}
                        </div>
                      </div>
                      
                    </div>
                  </div>
                </template>
              </div>
            </template>
          </div>
          
        </div>
      </div>
    </template>
  </div>
</template>

<style>
/* Enhanced prose styling for tool output */
.prose {
  color: #374151;
  line-height: 1.6;
}

.prose p {
  margin: 0.75em 0;
}

.prose h1, .prose h2, .prose h3 {
  margin: 1.5em 0 0.5em 0;
  font-weight: 600;
}

/* Enhanced text wrapping and overflow handling */
.break-words {
  word-wrap: break-word;
  word-break: break-word;
  overflow-wrap: break-word;
  hyphens: auto;
}

.overflow-x-auto {
  overflow-x: auto;
  max-width: 100%;
  scrollbar-width: thin;
  scrollbar-color: #e5e7eb #f3f4f6;
}

.overflow-x-auto::-webkit-scrollbar {
  height: 6px;
}

.overflow-x-auto::-webkit-scrollbar-track {
  background: #f3f4f6;
  border-radius: 3px;
}

.overflow-x-auto::-webkit-scrollbar-thumb {
  background: #e5e7eb;
  border-radius: 3px;
}

.overflow-x-auto::-webkit-scrollbar-thumb:hover {
  background: #d1d5db;
}

/* Enhanced code blocks */
.prose pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 0.5rem;
  padding: 1rem;
  font-size: 0.875rem;
  line-height: 1.5;
}

/* Enhanced animated ellipsis for processing states */
.animated-ellipsis {
  display: inline-block;
}

.animated-ellipsis::after {
  content: "";
  animation: ellipsis 1.5s ease-in-out infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  25% { content: "."; }
  50% { content: ".."; }
  75% { content: "..."; }
  100% { content: ""; }
}

/* Very subtle hover effects */
.group\/tool:hover {
  transform: none;
}

.group\/header:hover .group-hover\/header\:scale-110 {
  transform: scale(1.01);
}

.group\/header:hover .group-hover\/header\:text-gray-600 {
  color: rgb(75 85 99);
}

.group\/call:hover {
  transform: none;
}

/* Minimal transitions for all interactive elements */
* {
  transition-property: box-shadow, background-color, border-color, opacity, color;
  transition-timing-function: cubic-bezier(0.4, 0, 0.2, 1);
  transition-duration: 150ms;
}

/* Progress bar animations */
@keyframes progressPulse {
  0%, 100% {
    opacity: 1;
  }
  50% {
    opacity: 0.7;
  }
}

.animate-pulse {
  animation: progressPulse 2s cubic-bezier(0.4, 0, 0.6, 1) infinite;
}

/* Sophisticated loading animations */
@keyframes fadeInUp {
  from {
    opacity: 0;
    transform: translateY(10px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.group\/args, .group\/result, .group\/error {
  animation: fadeInUp 0.3s ease-out;
}

/* Enhanced badge and chip styling */
.rounded-full {
  box-shadow: 0 1px 2px 0 rgba(0, 0, 0, 0.05);
}

/* Hover effects for interactive elements */
.group\/request:hover {
  transform: none;
}

/* Remove focus outline */
button:focus {
  outline: none;
}

/* Tool result styling - matches ToolProgressDisplay exactly */
.json-result-container {
  /* No custom container - using standard app styling */
}

.json-formatted {
  /* No custom formatting - using standard app styling */
}

/* Enhanced gradient backgrounds */
.bg-gradient-to-r {
  background-size: 200% 100%;
  transition: background-position 0.3s ease;
}

.bg-gradient-to-r:hover {
  background-position: right center;
}

/* Status indicator animations */
@keyframes statusPulse {
  0%, 100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.8;
    transform: scale(1.05);
  }
}

.text-blue-600.animate-pulse {
  animation: statusPulse 1.5s ease-in-out infinite;
}

/* Enhanced card shadows and depth */
.shadow-sm {
  box-shadow: 0 1px 2px 0 rgba(0, 0, 0, 0.05);
}

.shadow-lg {
  box-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.1), 0 4px 6px -2px rgba(0, 0, 0, 0.05);
}

.hover\:shadow-lg:hover {
  box-shadow: 0 1px 3px -1px rgba(0, 0, 0, 0.05), 0 1px 2px -1px rgba(0, 0, 0, 0.03);
}

.hover\:shadow-md:hover {
  box-shadow: 0 1px 2px -1px rgba(0, 0, 0, 0.04), 0 0px 1px -1px rgba(0, 0, 0, 0.02);
}

/* Loading state improvements */
.animate-pulse {
  animation: pulse 2s cubic-bezier(0.4, 0, 0.6, 1) infinite;
}

@keyframes pulse {
  0%, 100% {
    opacity: 1;
  }
  50% {
    opacity: .5;
  }
}

/* Better text rendering */
.text-sm, .text-xs {
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
}

/* Enhanced emoji rendering */
.text-xs {
  font-variant-emoji: emoji;
}

/* Dark mode support (if implemented) */
@media (prefers-color-scheme: dark) {
  .prose {
    color: #e5e7eb;
  }
  
  .bg-white {
    background-color: #1f2937;
  }
  
  .border-gray-200 {
    border-color: #374151;
  }
  
  .text-gray-900 {
    color: #f9fafb;
  }
  
  .text-gray-700 {
    color: #d1d5db;
  }
  
  .text-gray-500 {
    color: #9ca3af;
  }
}

/* Responsive improvements */
@media (max-width: 640px) {
  .group\/tool {
    margin: 0 -0.5rem;
    border-radius: 0.75rem;
  }
  
  .space-y-3 > * + * {
    margin-top: 0.75rem;
  }
  
  .p-4 {
    padding: 1rem;
  }
}
</style>
