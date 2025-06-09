<script setup lang="ts">
import { computed, ref } from 'vue';
import type { 
  TimelineEvent, 
  TimelineReasoningContentEvent, 
  TimelineThoughtEvent, 
  TimelineReflectionContentEvent,
  TimelineToolEvent,
  TimelinePlanningContentEvent,
  PlanResult,
  ThinkingResult,
  ReflectionResult,
  CognitivePhaseError
} from './composables/useToolStateandLogic';

// Import Icons (subset of what ToolDisplay has, or pass them as props if preferred)
import {
  ChevronDownIcon,
  ChevronRightIcon,
  DocumentTextIcon,
  LightBulbIcon,
  MagnifyingGlassIcon,
  ExclamationTriangleIcon,
  CheckCircleIcon,
  XCircleIcon
  // Add other icons if directly used for specific event types not covered by helpers
} from '@heroicons/vue/24/outline';
import { marked } from 'marked';
import hljs from 'highlight.js';

// --- Props ---
const props = defineProps<{
  timelineEvents: TimelineEvent[];
  // Full subAgentTimelines needed for recursive calls if a tool is another sub-agent
  subAgentTimelines: Record<string, {
    events: Array<TimelineEvent>;
    status: 'in_progress' | 'completed' | 'error';
  }>;
  // Pass parent sub-agent's call_id for unique keys in expand/collapse toggles
  parentGroupId: string; 
  // Indicate nesting level for styling or logging if needed
  nestingLevel?: number; 
}>();

// --- Local State for expand/collapse within this timeline instance ---
const expandedSubAgentSections = ref<{ [key: string]: boolean }>({});

// --- Configure marked (copied from ToolDisplay) ---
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

// --- Local Helpers (copied or adapted from ToolDisplay.vue) ---
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[AgentTimelineDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};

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

const toggleSubAgentSection = (sectionType: string, groupId: string) => {
  // Ensure key is unique for this instance using parentGroupId
  const key = `${sectionType}_${groupId}`;
  expandedSubAgentSections.value[key] = !expandedSubAgentSections.value[key];
};

// --- Parsers for cognitive phase data (copied from ToolDisplay.vue) ---
const getParsedPlanForEvent = (parsedResult: PlanResult | CognitivePhaseError | undefined): { 
  thoughts?: string; 
  plan_steps?: Array<{ description: string; [key: string]: any }>;
  rawContent?: string;
  isError?: boolean;
  errorMessage?: string;
} | null => {
  if (!parsedResult) return null;
  if ('isError' in parsedResult && parsedResult.isError) {
    return { rawContent: parsedResult.originalContent ?? undefined, isError: true, errorMessage: parsedResult.message };
  }
  const result = parsedResult as PlanResult;
  const thoughts = result.thoughts;
  let processed_plan_steps: Array<{ description: string; [key: string]: any }> | undefined = undefined;
  let source_plan_data: any = result.plan_steps;
  if (!source_plan_data && (result as any).plan && Array.isArray((result as any).plan)) {
    source_plan_data = (result as any).plan;
  }
  if (source_plan_data && Array.isArray(source_plan_data)) {
    processed_plan_steps = source_plan_data.map((step: any) => {
      if (typeof step === 'string') return { description: step };
      if (step && typeof step.description === 'string') return step;
      return { description: String(step) };
    }).filter(step => step.description);
  }
  if (thoughts || (processed_plan_steps && processed_plan_steps.length > 0)) {
    return { thoughts, plan_steps: processed_plan_steps };
  }
  return { rawContent: JSON.stringify(parsedResult) }; 
};

const getParsedReasoningForEvent = (parsedResult: ThinkingResult | CognitivePhaseError | undefined): {
  thoughts?: string; summary?: string; key_insights?: string[];
  reasoning_steps?: Array<{ step: string; rationale?: string; evidence?: string[] }>;
  rawContent?: string; isError?: boolean; errorMessage?: string;
} | null => {
  if (!parsedResult) return null;
  if ('isError' in parsedResult && parsedResult.isError) {
    return { rawContent: parsedResult.originalContent ?? undefined, isError: true, errorMessage: parsedResult.message };
  }
  const result = parsedResult as ThinkingResult;
  if (result && (result.thoughts || result.summary || result.key_insights || result.reasoning_steps)) {
    return { thoughts: result.thoughts, summary: result.summary, key_insights: result.key_insights, reasoning_steps: result.reasoning_steps };
  }
  return { rawContent: JSON.stringify(parsedResult) }; 
};

const getParsedReflectionForEvent = (parsedResult: ReflectionResult | CognitivePhaseError | undefined): {
  is_adequate?: boolean; refined_response?: string; critique?: string; improvements?: string[];
  quality_score?: number; refinement_reasoning?: string; raw_critique_text?: string; 
  raw_refinement_text?: string; rawContent?: string; isError?: boolean; errorMessage?: string;
} | null => {
  if (!parsedResult) return null;
  if ('isError' in parsedResult && parsedResult.isError) {
    return { rawContent: parsedResult.originalContent ?? undefined, isError: true, errorMessage: parsedResult.message };
  }
  const result = parsedResult as ReflectionResult;
  if (result && typeof result.is_adequate === 'boolean') {
    return {
      is_adequate: result.is_adequate, refined_response: result.refined_response ?? undefined,
      critique: result.critique ?? undefined, improvements: result.improvements,
      quality_score: result.quality_score, refinement_reasoning: result.refinement_reasoning,
    };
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

// Computed property for filtered events with chronological sorting
const filteredEvents = computed(() => {
  // Sort events chronologically based on timestamp if available, otherwise preserve order
  const sortedEvents = [...props.timelineEvents].sort((a, b) => {
    // Extract timestamps from different event types
    const getEventTimestamp = (event: any) => {
      // First, try to use the direct timestamp property
      if (event.timestamp) {
        return event.timestamp;
      }
      
      // For tool events, use the timestamp from the data
      if (event.type === 'tool' && event.data?.execution_context?.timestamp_start) {
        return event.data.execution_context.timestamp_start;
      }
      
      // If no timestamp available, use type-based ordering to maintain logical flow
      const typePriority: Record<string, number> = {
        'planning_start': 100,
        'planning_content': 110, 
        'planning_end': 120,
        'reasoning_start': 200,
        'reasoning_chunk': 210,
        'reasoning_end': 220,
        'tool': 300, // Tools should come after reasoning usually
        'thought': 400, // Final thoughts/responses
        'reflection_start': 500,
        'reflection_content': 510,
        'reflection_end': 520,
      };
      return typePriority[event.type] || 999;
    };
    
    const timestampA = getEventTimestamp(a);
    const timestampB = getEventTimestamp(b);
    
    return timestampA - timestampB;
  });
  
  return sortedEvents;
});

</script>

<template>
  <div class="space-y-3" :class="{ 'ml-4': (nestingLevel || 0) > 0 }">
    <!-- Optional: Indent nested timelines -->
    <div v-if="(nestingLevel || 0) > 0" class="border-l-2 border-gray-200 pl-3">
      <span class="text-xs text-gray-500">Nested Execution (Level {{ nestingLevel }})</span>
    </div>

    <template v-for="event in filteredEvents" :key="event.id">
      <!-- Unified Planning Section -->
      <div v-if="event.type === 'planning_content'" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
        <button 
          @click="toggleSubAgentSection('planning', parentGroupId + '_' + event.id)"
          class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left">
          <component 
            :is="expandedSubAgentSections[`planning_${parentGroupId}_${event.id}`] ? ChevronDownIcon : ChevronRightIcon" 
            class="h-3 w-3 mr-1" />
          <span>Generated a plan</span>
        </button>
        <div v-if="expandedSubAgentSections[`planning_${parentGroupId}_${event.id}`]" class="space-y-2">
          <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
            <DocumentTextIcon class="h-3 w-3 text-gray-400" />
            <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Planning</span>
          </div>
          <div class="planning-content text-sm text-gray-800 prose prose-sm break-words">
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
          </div>
        </div>
      </div>
      
      <!-- Unified Reasoning Section -->
      <div v-if="event.type === 'reasoning_chunk'" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
        <button 
          @click="toggleSubAgentSection('thinking', parentGroupId + '_' + event.id)"
          class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left">
          <component 
            :is="expandedSubAgentSections[`thinking_${parentGroupId}_${event.id}`] ? ChevronDownIcon : ChevronRightIcon" 
            class="h-3 w-3 mr-1" />
          <span>Thought for a few seconds</span>
        </button>
        <div v-if="expandedSubAgentSections[`thinking_${parentGroupId}_${event.id}`]" class="space-y-2">
          <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
            <LightBulbIcon class="h-3 w-3 text-gray-400" />
            <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reasoning</span>
          </div>
          <div class="reasoning-content text-sm text-gray-800 prose prose-sm break-words">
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
          </div>
        </div>
      </div>

      <!-- Unified Reflection Section -->
      <div v-if="event.type === 'reflection_content'" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
        <button 
          @click="toggleSubAgentSection('reflection', parentGroupId + '_' + event.id)"
          class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left">
          <component 
            :is="expandedSubAgentSections[`reflection_${parentGroupId}_${event.id}`] ? ChevronDownIcon : ChevronRightIcon" 
            class="h-3 w-3 mr-1" />
          <span>Reflection</span>
        </button>
        <div v-if="expandedSubAgentSections[`reflection_${parentGroupId}_${event.id}`]" class="space-y-2">
          <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
            <MagnifyingGlassIcon class="h-3 w-3 text-gray-400" />
            <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reflection</span>
          </div>
          <div class="reflection-content text-sm text-gray-800 prose prose-sm break-words">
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
                  <span class="text-gray-700">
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
          </div>
        </div>
      </div>

      <!-- Tool calls by sub-agent -->
      <div v-if="event.type === 'tool'" class="bg-gray-100 rounded-lg p-3 border border-gray-200 shadow-sm">
        <template v-if="(event as TimelineToolEvent).data.execution_context?.execution_level === 'sub_agent' && (event as TimelineToolEvent).data.tool_call_id">
          <!-- This tool IS another sub-agent. Render its timeline recursively. -->
          <div class="text-sm font-medium text-gray-700 mb-2">
            Consulting Sub-Agent: {{ (event as TimelineToolEvent).data.name || 'Unknown Agent' }} 
            <span class="text-xs px-2 py-0.5 rounded-full ml-2" 
                  :class="{
                    'bg-green-100 text-green-700': subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status === 'completed',
                    'bg-red-100 text-red-700': subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status === 'error',
                    'bg-yellow-100 text-yellow-700': subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status === 'in_progress',
                  }">
              <span v-if="subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status === 'in_progress'">processing<span class="animated-ellipsis"></span></span>
              <span v-else>{{ subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status || 'loading' }}<span v-if="!subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]?.status" class="animated-ellipsis"></span></span>
            </span>
          </div>
          <AgentTimelineDisplay
            v-if="subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!]"
            :timelineEvents="subAgentTimelines[(event as TimelineToolEvent).data.tool_call_id!].events"
            :subAgentTimelines="props.subAgentTimelines" 
            :parentGroupId="(event as TimelineToolEvent).data.tool_call_id!"
            :nestingLevel="(props.nestingLevel || 0) + 1" />
          <div v-else class="text-xs text-gray-500 italic">Loading sub-agent details...</div>
        </template>
        <template v-else-if="(event as TimelineToolEvent).data.tool_call_id">
          <!-- This is a standard tool called by the sub-agent -->
          <div class="text-xs text-gray-600 mb-1 font-semibold">
            Tool Call: {{ (event as TimelineToolEvent).data.name || 'Unknown Tool' }}
          </div>
          <div class="text-sm space-y-1">
            <div v-if="(event as TimelineToolEvent).data.arguments && Object.keys((event as TimelineToolEvent).data.arguments).length > 0">
              <strong class="text-xs">Arguments:</strong>
              <div class="bg-white p-2 rounded text-xs font-mono text-gray-700 border border-gray-200 break-words overflow-x-auto">
                {{ JSON.stringify((event as TimelineToolEvent).data.arguments, null, 2) }}
              </div>
            </div>
            <div v-if="(event as TimelineToolEvent).data.result !== undefined && (event as TimelineToolEvent).data.result !== null">
              <strong class="text-xs">Result:</strong>
              <div class="bg-white p-2 rounded text-xs border border-gray-200 break-words overflow-x-auto">
                <span v-if="(event as TimelineToolEvent).data.result === 'Processing...'" class="text-gray-700">Processing<span class="animated-ellipsis"></span></span>
                <span v-else class="font-mono text-gray-700">{{ formatResult((event as TimelineToolEvent).data.result) }}</span>
              </div>
            </div>
             <div v-if="(event as TimelineToolEvent).data.status" class="mt-1">
              <span class="text-xs px-2 py-0.5 rounded-full"
                    :class="{
                      'bg-green-100 text-green-700': (event as TimelineToolEvent).data.status === 'completed',
                      'bg-red-100 text-red-700': (event as TimelineToolEvent).data.status === 'error',
                      'bg-yellow-100 text-yellow-700': (event as TimelineToolEvent).data.status === 'processing'
                    }">
                <span v-if="(event as TimelineToolEvent).data.status === 'processing'">processing<span class="animated-ellipsis"></span></span>
                <span v-else>{{ (event as TimelineToolEvent).data.status }}</span>
              </span>
            </div>
          </div>
        </template>
      </div>
      
      <!-- Final sub-agent response / Thought -->
      <div v-if="event.type === 'thought' && (event as TimelineThoughtEvent).status === 'completed'" 
           class="bg-gray-50 rounded-lg p-3 border border-gray-200">
        <div class="flex items-center gap-2 mb-2">
           <svg class="h-4 w-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
             <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" 
                   d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
           </svg>
          <div class="text-xs font-medium text-gray-700">
            {{ (event as TimelineThoughtEvent).content?.startsWith('**Request:**') ? 'Original Request' : 'Response / Thought' }}
          </div>
        </div>
        <div class="text-sm text-gray-800 prose prose-sm break-words" v-html="getMarkedContent((event as TimelineThoughtEvent).content || '')"></div>
      </div>
       <!-- Streaming thought -->
      <div v-if="event.type === 'thought' && (event as TimelineThoughtEvent).status === 'streaming'" 
           class="bg-blue-50 rounded-lg p-3 border border-blue-200 text-blue-700">
        <div class="flex items-center gap-2 mb-2">
          <LightBulbIcon class="h-4 w-4 text-blue-500 animate-pulse" />
          <div class="text-xs font-medium">Thinking<span class="animated-ellipsis"></span></div>
        </div>
        <div class="text-sm prose prose-sm break-words" v-html="getMarkedContent((event as TimelineThoughtEvent).content || '')"></div>
      </div>
    </template>
    
    <div v-if="!filteredEvents || filteredEvents.length === 0" class="text-center py-4 text-gray-500 text-sm italic">
      No execution details available for this step.
    </div>
  </div>
</template>

<style scoped>
/* Add any specific styles for AgentTimelineDisplay if needed */
.prose {
  color: #374151;
}

.prose p {
  margin: 0.5em 0;
}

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

/* Animated ellipsis for processing states */
.animated-ellipsis {
  display: inline-block;
}

.animated-ellipsis::after {
  content: "";
  animation: ellipsis 1.5s infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  25% { content: "."; }
  50% { content: ".."; }
  75% { content: "..."; }
  100% { content: ""; }
}

.prose pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 