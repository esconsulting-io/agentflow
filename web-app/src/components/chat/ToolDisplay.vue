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
  MagnifyingGlassIcon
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
  TimelineToolEvent,
  TimelinePlanningStartEvent,
  TimelinePlanningContentEvent,
  TimelinePlanningEndEvent,
  // Import the result and error types for cognitive phases
  PlanResult,
  ThinkingResult,
  ReflectionResult,
  CognitivePhaseError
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
const expandedSubAgentSections = ref<{ [key: string]: boolean }>({});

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
    return `<p class="text-red-500">Error rendering content.</p>`;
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
  if (status === 'completed') return 'Done';
  if (status === 'error') return 'Error';
  if (status === 'processing') return 'Running';
  return 'Tool';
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

// NEW HELPER FUNCTION to parse reasoning/thinking content from sub-agent timeline events
const getParsedReasoningForEvent = (parsedResult: ThinkingResult | CognitivePhaseError | undefined): {
  thoughts?: string;
  summary?: string;
  key_insights?: string[];
  reasoning_steps?: Array<{ step: string; rationale?: string; evidence?: string[] }>;
  rawContent?: string; // To hold original if parsing fails or error
  isError?: boolean;
  errorMessage?: string;
} | null => {
  if (!parsedResult) return null;

  if ('isError' in parsedResult && parsedResult.isError) {
    return { 
      rawContent: parsedResult.originalContent ?? undefined, 
      isError: true, 
      errorMessage: parsedResult.message 
    };
  }

  const result = parsedResult as ThinkingResult;
  // Accommodate structures like ThinkingResult or simpler thoughts objects
  if (result && (result.thoughts || result.summary || result.key_insights || result.reasoning_steps)) {
    return {
      thoughts: result.thoughts,
      summary: result.summary,
      key_insights: result.key_insights,
      reasoning_steps: result.reasoning_steps,
    };
  }
  // Fallback if the structure is not as expected, but not an explicit CognitivePhaseError
  return { rawContent: JSON.stringify(parsedResult) }; 
};

// NEW HELPER FUNCTION to parse plan content from sub-agent timeline events
const getParsedPlanForEvent = (parsedResult: PlanResult | CognitivePhaseError | undefined): { 
  thoughts?: string; 
  plan_steps?: Array<{ description: string; [key: string]: any }>;
  rawContent?: string;
  isError?: boolean;
  errorMessage?: string;
} | null => {
  if (!parsedResult) return null;

  if ('isError' in parsedResult && parsedResult.isError) {
    return { 
      rawContent: parsedResult.originalContent ?? undefined, 
      isError: true, 
      errorMessage: parsedResult.message 
    };
  }

  const result = parsedResult as PlanResult;
  
  const thoughts = result.thoughts;
  let processed_plan_steps: Array<{ description: string; [key: string]: any }> | undefined = undefined;

  let source_plan_data: any = result.plan_steps;

  // Fallback to legacy 'plan' field if plan_steps is not available or is not the primary structure expected
  if (!source_plan_data && (result as any).plan && Array.isArray((result as any).plan)) {
    source_plan_data = (result as any).plan;
  }

  if (source_plan_data && Array.isArray(source_plan_data)) {
    processed_plan_steps = source_plan_data.map((step: any) => {
      if (typeof step === 'string') {
        return { description: step };
      }
      if (step && typeof step.description === 'string') {
        return step; // It's already in the desired object format
      }
      // If it's an object but no description, or some other unexpected type, stringify it into description
      return { description: String(step) }; 
    }).filter(step => step.description); // Ensure steps have a description
  }

  if (thoughts || (processed_plan_steps && processed_plan_steps.length > 0)) {
    return { thoughts, plan_steps: processed_plan_steps };
  }
  // Fallback to raw content if no structured thoughts or plan steps are found
  return { rawContent: JSON.stringify(parsedResult) }; 
};

// NEW HELPER FUNCTION to parse reflection content from sub-agent timeline events
const getParsedReflectionForEvent = (parsedResult: ReflectionResult | CognitivePhaseError | undefined): {
  is_adequate?: boolean;
  refined_response?: string;
  critique?: string;
  improvements?: string[];
  quality_score?: number;
  refinement_reasoning?: string;
  raw_critique_text?: string; 
  raw_refinement_text?: string;
  rawContent?: string; 
  isError?: boolean;
  errorMessage?: string;
} | null => {
  if (!parsedResult) return null;

  if ('isError' in parsedResult && parsedResult.isError) {
    return { 
      rawContent: parsedResult.originalContent ?? undefined, 
      isError: true, 
      errorMessage: parsedResult.message 
    };
  }
  
  const result = parsedResult as ReflectionResult;

  // Check for ReflectionResult structure primarily
  if (result && typeof result.is_adequate === 'boolean') {
    return {
      is_adequate: result.is_adequate,
      refined_response: result.refined_response ?? undefined,
      critique: result.critique ?? undefined,
      improvements: result.improvements,
      quality_score: result.quality_score,
      refinement_reasoning: result.refinement_reasoning,
    };
  // This else-if block might be for handling simpler, non-standard reflection objects.
  // Depending on strictness of backend, it might not be necessary.
  } else if (result && ((result as any).critique || (result as any).refinementText)) {
      const critiqueVal = (result as any).critique || (result as any).critiqueText;
      const refinementVal = (result as any).refinementText;

      return {
          raw_critique_text: typeof critiqueVal === 'string' ? critiqueVal : undefined,
          raw_refinement_text: typeof refinementVal === 'string' ? refinementVal : undefined,
      };
  }
  return { rawContent: JSON.stringify(parsedResult) };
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

// Simple status indicators
const getStatusIcon = (status: string | undefined) => {
  if (status === 'completed') return CheckCircleIcon;
  if (status === 'error') return XCircleIcon;
  return WrenchScrewdriverIcon;
};

// Format result for display
const formatResult = (result: any): string => {
  if (!result) return 'No result';
  if (typeof result === 'string') return result;
  if (typeof result === 'object') {
    try {
      return JSON.stringify(result, null, 2);
    } catch {
      return String(result);
    }
  }
  return String(result);
};

// --- Sub-agent section toggle ---
const toggleSubAgentSection = (sectionType: string, groupId: string) => {
  const key = `${sectionType}_${groupId}`;
  expandedSubAgentSections.value[key] = !expandedSubAgentSections.value[key];
};

// --- Filtered timeline events (remove unnecessary start/end blocks) ---
const getFilteredTimelineEventsForGroup = (groupId: string | undefined): TimelineEvent[] => {
  if (!groupId || !props.subAgentTimelines || !props.subAgentTimelines[groupId]) {
    return [];
  }
  
  const allEvents = props.subAgentTimelines[groupId].events || [];
  
  // Group events by type and keep only the most meaningful ones
  const eventGroups: { [key: string]: TimelineEvent[] } = {};
  
  allEvents.forEach(event => {
    const groupKey = event.type.split('_')[0]; // planning, reasoning, reflection, etc.
    if (!eventGroups[groupKey]) {
      eventGroups[groupKey] = [];
    }
    eventGroups[groupKey].push(event);
  });
  
  const filteredEvents: TimelineEvent[] = [];
  
  // For each group, pick the most representative event
  Object.entries(eventGroups).forEach(([groupKey, events]) => {
    if (groupKey === 'planning') {
      // Use the content event if available, otherwise skip
      const contentEvent = events.find(e => e.type === 'planning_content');
      if (contentEvent) filteredEvents.push(contentEvent);
    } else if (groupKey === 'reasoning') {
      // Use the chunk event if available, otherwise skip
      const chunkEvent = events.find(e => e.type === 'reasoning_chunk');
      if (chunkEvent) filteredEvents.push(chunkEvent);
    } else if (groupKey === 'reflection') {
      // Use the content event if available, otherwise skip
      const contentEvent = events.find(e => e.type === 'reflection_content');
      if (contentEvent) filteredEvents.push(contentEvent);
    } else if (groupKey === 'tool' || groupKey === 'thought') {
      // Keep all tool and thought events
      filteredEvents.push(...events);
    }
  });
  
  // Sort chronologically by timestamp if available, otherwise by original order
  return filteredEvents.sort((a, b) => {
    // For thought events, prioritize completed ones at the end
    if (a.type === 'thought' && b.type === 'thought') {
      const aCompleted = (a as TimelineThoughtEvent).status === 'completed';
      const bCompleted = (b as TimelineThoughtEvent).status === 'completed';
      if (aCompleted && !bCompleted) return 1; // a goes after b
      if (!aCompleted && bCompleted) return -1; // b goes after a
    }
    
    // Default chronological order (events are typically in the right order already)
    return 0;
  });
};

</script>

<template>
  <!-- ChatGPT-inspired simple tool display -->
  <div class="space-y-2">
    <template v-for="group in groupedToolResponses" :key="group.id">
      <div class="border border-gray-200 rounded-lg overflow-hidden">
        
        <!-- Tool header - ChatGPT style -->
        <button
          @click="emit('toggleToolExpansion', group.id)"
          class="w-full flex items-center justify-between p-3 text-left hover:bg-gray-50 transition-colors"
        >
          <div class="flex items-center space-x-3">
            <!-- Simple icon -->
            <component 
              :is="getStatusIcon(group.status)" 
              class="h-4 w-4 text-gray-600" 
            />
            
            <!-- Tool name, call count, and status -->
            <div class="flex items-center space-x-2">
              <span class="text-sm font-medium text-gray-900">
                {{ group.name || 'Tool' }}
              </span>
              <!-- Show call count for multiple calls -->
              <span v-if="group.type === 'tool' && group.calls.length > 1" 
                    class="text-xs bg-gray-100 text-gray-600 px-2 py-0.5 rounded-full font-medium">
                {{ group.calls.length }} calls
              </span>
              <span class="text-xs text-gray-500">
                {{ getStatusText(group.status) }}
              </span>
            </div>
          </div>
          
          <!-- Expand/collapse arrow -->
          <component 
            :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" 
            class="h-4 w-4 text-gray-400" 
          />
        </button>

        <!-- Tool details - collapsible -->
        <div v-if="expandedTools[group.id]" class="border-t border-gray-200 bg-gray-50 p-3">
          <!-- Sub-agent timeline content -->
          <div v-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id">
            <!-- Remove the redundant Enhanced Sub-Agent Header -->
            
            <!-- Sub-agent timeline events -->
            <div class="space-y-3">
              <!-- 1. Show the actual request from master agent first -->
              <div v-if="group.subAgentCall?.arguments" class="bg-gray-50 rounded-lg p-3 border border-gray-200">
                <div class="flex items-center gap-2 mb-2">
                  <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                          d="M17 8l4 4m0 0l-4 4m4-4H3" />
                  </svg>
                  <div class="text-xs font-medium text-gray-700">Request</div>
                </div>
                
                <div class="text-sm text-gray-800 break-words">
                  <div class="mb-2">{{ group.subAgentCall.arguments.message || 'Request content' }}</div>
                  <div v-if="group.subAgentCall.arguments.additional_context" class="text-xs text-gray-600 pt-2 border-t border-gray-200">
                    <span class="font-medium">Additional Context:</span> {{ group.subAgentCall.arguments.additional_context }}
                  </div>
                </div>
              </div>

              <!-- 2. Show filtered timeline events with consistent styling -->
              <template v-for="event in getFilteredTimelineEventsForGroup(group.subAgentCall.tool_call_id)" :key="event.id">
                
                <!-- Unified Planning Section -->
                <div v-if="event.type === 'planning_content'" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                  <button 
                    @click="toggleSubAgentSection('planning', group.subAgentCall.tool_call_id)"
                    class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left"
                  >
                    <component 
                      :is="expandedSubAgentSections[`planning_${group.subAgentCall.tool_call_id}`] ? ChevronDownIcon : ChevronRightIcon" 
                      class="h-3 w-3 mr-1" 
                    />
                    <span>Generated a plan</span>
                  </button>
                  
                  <div v-if="expandedSubAgentSections[`planning_${group.subAgentCall.tool_call_id}`]" class="space-y-2">
                    <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                      <DocumentTextIcon class="h-3 w-3 text-gray-400" />
                      <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Planning</span>
                    </div>
                    <div class="planning-content text-sm text-gray-800 prose prose-sm break-words">
                      <!-- MODIFIED SECTION for structured plan display -->
                      <template v-if="(() => { const plan = getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult); return plan && !plan.rawContent && !plan.isError; })()">
                        <div v-if="getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.thoughts"
                             v-html="getMarkedContent(getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)!.thoughts!)"
                             class="mb-2">
                        </div>
                        <ul v-if="getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.plan_steps && getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)!.plan_steps!.length > 0"
                            class="list-decimal pl-5 space-y-1">
                          <li v-for="(step, index) in getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)!.plan_steps!" :key="index"
                              v-html="getMarkedContent(step.description || String(step))">
                          </li>
                        </ul>
                      </template>
                      <div v-else-if="getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.isError" 
                           class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
                        Error: {{ getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.errorMessage }}
                        <details v-if="getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.rawContent" class="mt-1">
                          <summary class="cursor-pointer">Show raw error content</summary>
                          <pre class="text-xs whitespace-pre-wrap">{{ getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.rawContent }}</pre>
                        </details>
                      </div>
                      <div v-else v-html="getMarkedContent('Raw content: ' + (getParsedPlanForEvent((event as TimelinePlanningContentEvent).parsedResult)?.rawContent || (event as TimelinePlanningContentEvent).content || 'No planning content.'))">
                      </div>
                      <!-- END MODIFIED SECTION -->
                    </div>
                  </div>
                </div>
                
                <!-- Unified Reasoning Section -->
                <div v-if="event.type === 'reasoning_chunk'" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                  <button 
                    @click="toggleSubAgentSection('thinking', group.subAgentCall.tool_call_id)"
                    class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left"
                  >
                    <component 
                      :is="expandedSubAgentSections[`thinking_${group.subAgentCall.tool_call_id}`] ? ChevronDownIcon : ChevronRightIcon" 
                      class="h-3 w-3 mr-1" 
                    />
                    <span>Thought for a few seconds</span>
                  </button>
                  
                  <div v-if="expandedSubAgentSections[`thinking_${group.subAgentCall.tool_call_id}`]" class="space-y-2">
                    <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                      <LightBulbIcon class="h-3 w-3 text-gray-400" />
                      <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reasoning</span>
                    </div>
                    <div class="reasoning-content text-sm text-gray-800 prose prose-sm break-words">
                      <!-- MODIFIED SECTION for structured reasoning display -->
                      <template v-if="(() => { const reasoning = getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult); return reasoning && !reasoning.rawContent && !reasoning.isError; })()">
                        <div v-if="getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.thoughts" 
                             v-html="getMarkedContent(getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)!.thoughts!)" 
                             class="mb-2">
                        </div>
                        <div v-if="getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.summary" 
                             v-html="getMarkedContent('**Summary:** ' + getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)!.summary!)" 
                             class="mb-2">
                        </div>
                        <ul v-if="getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.key_insights && getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)!.key_insights!.length > 0"
                            class="list-disc pl-5 space-y-1 mb-2">
                            <div class="font-semibold text-xs text-gray-600">Key Insights:</div>
                          <li v-for="(insight, index) in getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)!.key_insights!" :key="index"
                              v-html="getMarkedContent(insight)">
                          </li>
                        </ul>
                        <div v-if="getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.reasoning_steps && getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)!.reasoning_steps!.length > 0">
                            <div class="font-semibold text-xs text-gray-600 mb-1">Reasoning Steps:</div>
                            <ul class="list-none pl-0 space-y-2">
                                <li v-for="(step, index) in getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)!.reasoning_steps!" :key="index" class="relative pl-5 before:absolute before:left-0 before:top-2 before:h-1.5 before:w-1.5 before:rounded-full before:bg-gray-300">
                                    <div v-html="getMarkedContent(step.step)"></div>
                                    <div v-if="step.rationale" class="text-xs text-gray-600 pl-2 italic" v-html="getMarkedContent(step.rationale)"></div>
                                </li>
                            </ul>
                        </div>
                      </template>
                      <div v-else-if="getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.isError"
                           class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
                           Error: {{ getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.errorMessage }}
                        <details v-if="getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.rawContent" class="mt-1">
                          <summary class="cursor-pointer">Show raw error content</summary>
                          <pre class="text-xs whitespace-pre-wrap">{{ getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.rawContent }}</pre>
                        </details>
                      </div>
                      <div v-else v-html="getMarkedContent('Raw content: ' + (getParsedReasoningForEvent((event as TimelineReasoningContentEvent).parsedResult)?.rawContent || (event as TimelineReasoningContentEvent).content || 'No reasoning content.'))">
                      </div>
                      <!-- END MODIFIED SECTION -->
                    </div>
                  </div>
                </div>
                
                <!-- Unified Reflection Section -->
                <div v-if="event.type === 'reflection_content'" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                  <button 
                    @click="toggleSubAgentSection('reflection', group.subAgentCall.tool_call_id)"
                    class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left"
                  >
                    <component 
                      :is="expandedSubAgentSections[`reflection_${group.subAgentCall.tool_call_id}`] ? ChevronDownIcon : ChevronRightIcon" 
                      class="h-3 w-3 mr-1" 
                    />
                    <span>Reflection</span>
                  </button>
                  
                  <div v-if="expandedSubAgentSections[`reflection_${group.subAgentCall.tool_call_id}`]" class="space-y-2">
                    <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                      <MagnifyingGlassIcon class="h-3 w-3 text-gray-400" />
                      <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reflection</span>
                    </div>
                    <div class="reflection-content text-sm text-gray-800 prose prose-sm break-words">
                      <!-- MODIFIED SECTION for structured reflection display -->
                      <template v-if="(() => { const reflection = getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult); return reflection && !reflection.rawContent && !reflection.isError; })()">
                        <template v-if="(() => { const r = getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult); return r && typeof r.is_adequate === 'boolean'; })()">
                           <div v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.is_adequate === false && getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.refined_response" 
                                class="mb-2 p-2 bg-yellow-50 border border-yellow-200 rounded-md flex items-center text-yellow-700 text-xs">
                              <ExclamationTriangleIcon class="h-4 w-4 mr-2 flex-shrink-0" />
                              <span class="font-medium">Response was refined.</span>
                           </div>
                           <div class="mb-2 flex items-center text-xs font-medium">
                            <CheckCircleIcon v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.is_adequate" class="h-4 w-4 mr-1.5 text-green-500 flex-shrink-0" />
                            <XCircleIcon v-else class="h-4 w-4 mr-1.5 text-red-500 flex-shrink-0" />
                            <span :class="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.is_adequate ? 'text-green-700' : 'text-red-700'">
                                {{ getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.is_adequate ? 'Response deemed adequate' : 'Response deemed inadequate' }}
                            </span>
                           </div>
                           <div v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.critique" class="mb-2">
                            <strong class="text-xs text-gray-600">Critique:</strong>
                            <div v-html="getMarkedContent(getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)!.critique!)"></div>
                           </div>
                           <ul v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.improvements && getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)!.improvements!.length > 0"
                                class="list-disc pl-5 space-y-1 mb-2">
                            <strong class="text-xs text-gray-600">Suggested Improvements:</strong>
                            <li v-for="(improvement, index) in getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)!.improvements!" :key="index"
                                v-html="getMarkedContent(improvement)">
                            </li>
                           </ul>
                           <div v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.refinement_reasoning" class="mb-2">
                            <strong class="text-xs text-gray-600">Refinement Reasoning:</strong>
                            <div v-html="getMarkedContent(getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)!.refinement_reasoning!)"></div>
                           </div>
                        </template>
                        <!-- Handle simpler reflection structures (just critique/refinement text) -->
                        <template v-else-if="(() => { const r = getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult); return r && (r.raw_critique_text || r.raw_refinement_text); })()">
                            <div v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.raw_critique_text" class="mb-2">
                               <strong class="text-xs text-gray-600">Critique:</strong>
                               <div v-html="getMarkedContent(getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)!.raw_critique_text!)"></div>
                            </div>
                            <div v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.raw_refinement_text" class="mt-1">
                               <strong class="text-xs text-gray-600">Refinement:</strong>
                               <div v-html="getMarkedContent(getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)!.raw_refinement_text!)"></div>
                            </div>
                        </template>
                      </template>
                      <div v-else-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.isError"
                           class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
                           Error: {{ getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.errorMessage }}
                        <details v-if="getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.rawContent" class="mt-1">
                          <summary class="cursor-pointer">Show raw error content</summary>
                          <pre class="text-xs whitespace-pre-wrap">{{ getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.rawContent }}</pre>
                        </details>
                      </div>
                      <div v-else v-html="getMarkedContent('Raw content: ' + (getParsedReflectionForEvent((event as TimelineReflectionContentEvent).parsedResult)?.rawContent || (event as TimelineReflectionContentEvent).content || 'No reflection content.'))">
                      </div>
                      <!-- END MODIFIED SECTION -->
                    </div>
                  </div>
                </div>
                
                <!-- Tool calls by sub-agent -->
                <div v-if="event.type === 'tool'" class="bg-green-50 rounded-lg p-3 border border-green-200">
                  <div class="text-xs text-green-600 mb-1">Tool Call</div>
                  <div class="text-sm">
                    <div><strong>Tool:</strong> {{ (event as TimelineToolEvent).data.name || 'Unknown' }}</div>
                    
                    <!-- Arguments -->
                    <div v-if="(event as TimelineToolEvent).data.arguments && Object.keys((event as TimelineToolEvent).data.arguments).length > 0" class="mt-2">
                      <div class="text-xs font-medium text-gray-600 mb-1">Arguments:</div>
                      <div class="bg-white p-2 rounded text-xs font-mono text-gray-700 border border-gray-200 break-words overflow-x-auto">
                        {{ JSON.stringify((event as TimelineToolEvent).data.arguments, null, 2) }}
                      </div>
                    </div>
                    
                    <!-- Result -->
                    <div v-if="(event as TimelineToolEvent).data.result" class="mt-2">
                      <div class="text-xs font-medium text-gray-600 mb-1">Result:</div>
                      <div class="bg-white p-2 rounded text-xs font-mono text-gray-700 border border-gray-200 break-words overflow-x-auto">
                        {{ formatResult((event as TimelineToolEvent).data.result) }}
                      </div>
                    </div>
                    
                    <!-- Status -->
                    <div class="mt-2">
                      <span class="text-xs px-2 py-1 rounded"
                            :class="{
                              'bg-green-100 text-green-800': (event as TimelineToolEvent).data.status === 'completed',
                              'bg-red-100 text-red-800': (event as TimelineToolEvent).data.status === 'error',
                              'bg-yellow-100 text-yellow-800': (event as TimelineToolEvent).data.status === 'processing'
                            }">
                        {{ (event as TimelineToolEvent).data.status || 'processing' }}
                      </span>
                    </div>
                  </div>
                </div>
                
                <!-- Final sub-agent response - Show only the LAST completed thought to avoid duplication -->
                <div v-if="event.type === 'thought' && (event as TimelineThoughtEvent).status === 'completed' && 
                           event === getTimelineEventsForGroup(group.subAgentCall.tool_call_id).filter(e => e.type === 'thought' && (e as TimelineThoughtEvent).status === 'completed').slice(-1)[0]" 
                     class="bg-gray-50 rounded-lg p-3 border border-gray-200">
                  <div class="flex items-center gap-2 mb-2">
                    <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                            d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
                    </svg>
                    <div class="text-xs font-medium text-gray-700">Response</div>
                  </div>
                  
                  <div class="text-sm text-gray-800 prose prose-sm break-words">
                    <div v-html="getMarkedContent((event as TimelineThoughtEvent).content || '')"></div>
                  </div>
                </div>
                
              </template>
              
              <!-- Show message if no timeline events -->
              <div v-if="getTimelineEventsForGroup(group.subAgentCall.tool_call_id).length === 0" class="text-center py-4 text-gray-500 text-sm">
                No sub-agent execution details available
              </div>
              
            </div>
          </div>
          
          <!-- Regular tool execution details - Enhanced for multiple calls -->
          <div v-if="group.type === 'tool'" class="space-y-3">
            <!-- Single call - simple display -->
            <template v-if="group.calls.length === 1">
              <template v-for="tool in group.calls" :key="tool.execution_id">
                
                <!-- Arguments -->
                <div v-if="tool.arguments && Object.keys(tool.arguments).length > 0" class="mb-3">
                  <div class="text-xs font-medium text-gray-600 mb-2">Arguments</div>
                  <div class="bg-white rounded-lg p-3 text-sm font-mono text-gray-700 border border-gray-200">
                    {{ JSON.stringify(tool.arguments, null, 2) }}
                  </div>
                </div>

                <!-- Result -->
                <div v-if="tool.result !== undefined && tool.result !== null" class="mb-3">
                  <div class="text-xs font-medium text-gray-600 mb-2">Result</div>
                  <div class="bg-white rounded-lg p-3 text-sm font-mono text-gray-700 border border-gray-200">
                    <div v-if="typeof tool.result === 'string'">
                      {{ tool.result }}
                    </div>
                    <pre v-else class="overflow-x-auto">{{ formatResult(tool.result) }}</pre>
                  </div>
                </div>

                <!-- Error -->
                <div v-if="tool.error" class="mb-3">
                  <div class="text-xs font-medium text-red-600 mb-2">Error</div>
                  <div class="bg-red-50 border border-red-200 rounded-lg p-3 text-sm text-red-700">
                    {{ typeof tool.error === 'string' ? tool.error : JSON.stringify(tool.error) }}
                  </div>
                </div>

              </template>
            </template>
            
            <!-- Multiple calls - enhanced card display -->
            <template v-else>
              <template v-for="(tool, index) in group.calls" :key="tool.execution_id">
                
                <!-- Individual call card -->
                <div class="bg-white rounded-lg border border-gray-200 overflow-hidden">
                  <!-- Call header -->
                  <div class="bg-gray-50 px-3 py-2 border-b border-gray-200">
                    <div class="flex items-center justify-between">
                      <div class="flex items-center space-x-2">
                        <span class="text-xs font-medium text-gray-700">Call {{ index + 1 }}</span>
                        <component 
                          :is="getStatusIcon(tool.status)" 
                          class="h-3 w-3"
                          :class="{
                            'text-green-600': tool.status === 'completed',
                            'text-red-600': tool.status === 'error',
                            'text-amber-600': tool.status === 'processing',
                            'text-gray-400': !tool.status
                          }"
                        />
                      </div>
                      <span class="text-xs text-gray-500">
                        {{ getStatusText(tool.status) }}
                      </span>
                    </div>
                  </div>
                  
                  <!-- Call content -->
                  <div class="p-3 space-y-3">
                    
                    <!-- Arguments -->
                    <div v-if="tool.arguments && Object.keys(tool.arguments).length > 0">
                      <div class="text-xs font-medium text-gray-600 mb-2">Arguments</div>
                      <div class="bg-gray-50 rounded p-2 text-sm font-mono text-gray-700 border border-gray-100">
                        {{ JSON.stringify(tool.arguments, null, 2) }}
                      </div>
                    </div>

                    <!-- Result -->
                    <div v-if="tool.result !== undefined && tool.result !== null">
                      <div class="text-xs font-medium text-gray-600 mb-2">Result</div>
                      <div class="bg-gray-50 rounded p-2 text-sm font-mono text-gray-700 border border-gray-100">
                        <div v-if="typeof tool.result === 'string'">
                          {{ tool.result }}
                        </div>
                        <pre v-else class="overflow-x-auto">{{ formatResult(tool.result) }}</pre>
                      </div>
                    </div>
                    <!-- Error -->
                    <div v-if="tool.error">
                      <div class="text-xs font-medium text-red-600 mb-2">Error</div>
                      <div class="bg-red-50 border border-red-200 rounded p-2 text-sm text-red-700">
                        {{ typeof tool.error === 'string' ? tool.error : JSON.stringify(tool.error) }}
                      </div>
                    </div>
                    
                  </div>
                </div>
              </template>
            </template>
          </div>
          
        </div>
      </div>
    </template>
  </div>
</template>

<style>
/* Simple prose styling for tool output */
.prose {
  color: #374151;
}

.prose p {
  margin: 0.5em 0;
}

/* Text wrapping and overflow handling */
.break-words {
  word-wrap: break-word;
  word-break: break-word;
  overflow-wrap: break-word;
  hyphens: auto;
}

.overflow-x-auto {
  overflow-x: auto;
  max-width: 100%;
}

/* Ensure code blocks don't overflow */
.prose pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style>
