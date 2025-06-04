<script setup lang="ts">
import { ref, watch, nextTick, onUnmounted, computed } from 'vue';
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
  CheckCircleIcon,
  WrenchScrewdriverIcon,
  RectangleGroupIcon,
  MagnifyingGlassIcon,
  ExclamationTriangleIcon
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
  thinkingState: {
    isActive: boolean;
    accumulatedText: string;
    error?: string | null;
    summary?: string | null;
    call_id?: string | null;
  } | null;
  plannerState: {
    isPlanning: boolean;
  } | null;
  reflectionState: {
    isReflecting: boolean;
  } | null;
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleToolExpansion', callId: string): void;
  (e: 'copyToClipboard', text: string): void;
  (e: 'retryToolCall', toolCall: DisplayToolResponse): void;
  (e: 'suggestion-click', suggestion: string): void;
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

// Simple suggestions following ChatGPT's approach
const suggestions = ref([
  "What tools are available?",
  "Add two numbers using calculator",
  "Help me understand your capabilities", 
  "Show me some examples"
]);

const getMarkedContent = (content: string): string => {
  try {
    const rawHtml = marked(content) as string;
    return rawHtml;
  } catch (e) {
    console.error('[ChatMessageDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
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

const parsePlanContent = (text: string) => {
  try {
    const parsed = JSON.parse(text);
    if (parsed && (parsed.thoughts || parsed.plan)) {
      return parsed;
    }
  } catch {}
  return null;
};

const shouldShowPlan = (message: Message) => !!(message.planDetails && message.planDetails.timestamp);
const shouldShowThinking = (message: Message) => !!(message.thinkingDetails && message.thinkingDetails.timestamp);
const shouldShowTools = (message: Message) => !!(message.groupedToolResponses && message.groupedToolResponses.length > 0);
const shouldShowReflection = (message: Message) => !!(message.reflectionDetails && message.reflectionDetails.timestamp && message.reflectionDetails.status !== 'pending');

const isSimpleAdequateJson = (text: string): boolean => {
  if (!text) return false;
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === 'object' && parsed.adequate === true;
  } catch {
    return false;
  }
};

// Helper to format thinking content as markdown
const formatThinkingContent = (content: string): string => {
  if (!content) return '';
  
  // If it looks like JSON, try to parse and format it
  if (content.trim().startsWith('{') && content.trim().endsWith('}')) {
    try {
      const parsed = JSON.parse(content);
      if (parsed.thoughts) {
        return getMarkedContent(parsed.thoughts);
      }
      if (parsed.plan) {
        const planText = Array.isArray(parsed.plan) 
          ? parsed.plan.map((step: any, i: number) => `${i + 1}. ${step}`).join('\n')
          : String(parsed.plan);
        return getMarkedContent(planText);
      }
    } catch {
      // Fall through to treat as regular text
    }
  }
  
  return getMarkedContent(content);
};

interface DisplayItem {
  type: 'planning' | 'thinking' | 'tools' | 'content' | 'reflection';
  key: string;
  timestamp: number;
  data: any;
}

const getSortedDisplayItems = (message: Message): DisplayItem[] => {
  const items: DisplayItem[] = [];
  const baseMessageTimestamp = message.timestamp || Date.now(); 

  let itemTimestamp = baseMessageTimestamp;

  // 1. Planning
  if (shouldShowPlan(message) && 
      message.planDetails && 
      (message.planDetails.status === 'completed' || message.planDetails.status === 'error')) {
    itemTimestamp = message.planDetails.timestamp || itemTimestamp;
    items.push({
      type: 'planning',
      key: `plan-${message.id}`,
      data: message.planDetails,
      timestamp: itemTimestamp
    });
  }

  // 2. Tool Executions
  if (shouldShowTools(message) && message.groupedToolResponses) {
    itemTimestamp = (items.length > 0 ? items[items.length - 1].timestamp + 1 : baseMessageTimestamp + 1);
    // A more sophisticated tool timestamp would use the earliest tool_start if available from message.toolResponses
    items.push({
      type: 'tools',
      key: `tools-${message.id}`,
      data: message.groupedToolResponses,
      timestamp: itemTimestamp
    });
  }

  // 3. Thinking
  if (shouldShowThinking(message) && message.thinkingDetails) {
    itemTimestamp = (items.length > 0 ? items[items.length - 1].timestamp + 1 : baseMessageTimestamp + 2);
    if (message.thinkingDetails.timestamp) {
        itemTimestamp = message.thinkingDetails.timestamp;
    }
    items.push({
      type: 'thinking',
      key: `thinking-${message.id}`,
      data: message.thinkingDetails,
      timestamp: itemTimestamp
    });
  }

  // 4. Content
  let mainContentData = message.content;
  let contentItemTimestamp = (items.length > 0 ? items[items.length - 1].timestamp + 100 : baseMessageTimestamp + 3);
  const reflectionResult = message.reflectionDetails?.result;
  const reflectionTimestamp = message.reflectionDetails?.timestamp;

  if (reflectionResult?.is_adequate === false && reflectionResult.refined_response) {
    mainContentData = reflectionResult.refined_response;
    // If content is refined, its effective display time is just before the final reflection block.
    if (reflectionTimestamp) {
         contentItemTimestamp = reflectionTimestamp -1; // Position refined content just before its reflection block if possible
    } else {
        // fallback if reflection timestamp is somehow missing
        contentItemTimestamp = (items.length > 0 ? items[items.length - 1].timestamp + 100 : baseMessageTimestamp + 500);
    }
  }
  
  if (mainContentData) {
    items.push({
      type: 'content',
      key: `content-${message.id}`,
      data: mainContentData,
      timestamp: contentItemTimestamp
    });
  }

  // 5. Reflection Section Display
  if (shouldShowReflection(message) && message.reflectionDetails && reflectionTimestamp) {
    let reflectionSectionDisplayTimestamp = reflectionTimestamp;

    if (reflectionResult?.is_adequate === true) {
      // Adequate: Reflection section should appear AFTER the main content.
      const contentItemReference = items.find(it => it.type === 'content');
      if (contentItemReference) {
        reflectionSectionDisplayTimestamp = contentItemReference.timestamp + 1; // Ensure it's after content
      } else {
        // No content item, but reflection is adequate, place it after all other items.
        reflectionSectionDisplayTimestamp = (items.length > 0 ? Math.max(...items.map(it => it.timestamp)) +1 : baseMessageTimestamp + 400);
      }
    } else if (reflectionResult?.is_adequate === false) {
      // Refinement occurred or suggested (is_adequate is false): Reflection section itself appears absolutely last.
      reflectionSectionDisplayTimestamp = Date.now() + 100000; // Force it to be very, very last by a large margin
    }
    // If reflection is ongoing (no result yet), it uses its natural start timestamp (reflectionTimestamp).
    
    items.push({
      type: 'reflection',
      key: `reflection-${message.id}`,
      data: message.reflectionDetails,
      timestamp: reflectionSectionDisplayTimestamp
    });
  }
  return items.sort((a, b) => a.timestamp - b.timestamp);
};

// Status tracking with minimum display times - fixed to avoid recursive updates
const currentDisplayedStatus = ref<{text: string; type: string}>({ text: 'Processing...', type: 'default' });
const statusChangeTimer = ref<ReturnType<typeof setTimeout> | null>(null);
const lastStatusChangeTime = ref<number>(0);

const MIN_STATUS_DISPLAY_TIME = 800; // milliseconds

const clearStatusTimer = () => {
  if (statusChangeTimer.value) {
    clearTimeout(statusChangeTimer.value);
    statusChangeTimer.value = null;
  }
};

const detectActiveStatusInternal = (): {text: string; type: string} | null => {
  if (props.activeToolCallInfo?.name) {
    const indicatorName = props.activeToolCallInfo.name;
    if (indicatorName.includes('Thinking')) return { text: "Thinking...", type: 'thinking' };
    if (indicatorName.includes('Planning')) return { text: "Planning...", type: 'planning' };
    if (indicatorName.includes('Reflecting')) return { text: "Reflecting...", type: 'reflection' };
    if (indicatorName.includes('Running') || indicatorName.includes('Agent')) {
      const isSubAgent = indicatorName.toLowerCase().includes('agent');
      let displayText = indicatorName.endsWith('...') ? indicatorName : `${indicatorName}...`;
      if (indicatorName.includes('run_soql_query')) displayText = 'Running Salesforce Query...';
      return { text: displayText, type: isSubAgent ? 'sub_agent' : 'tool' };
    }
    return { text: indicatorName.endsWith('...') ? indicatorName : `${indicatorName}...`, type: 'default' };
  }
  if (props.thinkingState?.isActive) return { text: "Thinking...", type: 'thinking' };
  if (props.plannerState?.isPlanning) return { text: "Planning...", type: 'planning' };
  if (props.reflectionState?.isReflecting) return { text: "Reflecting...", type: 'reflection' };
  return null;
};

watch(
  () => [props.activeToolCallInfo, props.thinkingState, props.plannerState, props.reflectionState, props.isLoading],
  () => {
    const activeStatus = detectActiveStatusInternal();
    let newStatusToDisplay: {text: string; type: string} | null = null;

    if (activeStatus) {
      newStatusToDisplay = activeStatus;
    } else if (props.isLoading) { // Global loading, but no specific phase detected by activeToolCallInfo yet
      newStatusToDisplay = { text: "Processing...", type: 'default' };
    }
    
    const currentText = currentDisplayedStatus.value?.text || null;
    const newText = newStatusToDisplay?.text || null;

    if (currentText !== newText) {
      const now = Date.now();
      const timeSinceLastChange = now - lastStatusChangeTime.value;
      clearStatusTimer();

      if (newStatusToDisplay && timeSinceLastChange < MIN_STATUS_DISPLAY_TIME && lastStatusChangeTime.value > 0) {
        const remainingTime = MIN_STATUS_DISPLAY_TIME - timeSinceLastChange;
        statusChangeTimer.value = setTimeout(() => {
          currentDisplayedStatus.value = newStatusToDisplay as {text: string; type: string}; // newStatusToDisplay is checked
          lastStatusChangeTime.value = Date.now();
        }, remainingTime);
      } else {
        currentDisplayedStatus.value = newStatusToDisplay || { text: "", type: "empty" }; // Fallback to empty if null
        lastStatusChangeTime.value = newStatusToDisplay ? now : 0;
      }
    }
  },
  { deep: true, immediate: true }
);

const lastMessageStatusContext = computed(() => {
  const activeStatus = detectActiveStatusInternal();
  if (activeStatus) {
    return activeStatus;
  }

  // If globally loading (props.isLoading) and no specific active phase from detectActiveStatusInternal,
  // this typically means the initial request is being processed.
  if (props.isLoading) {
      return { text: "Processing...", type: 'default' };
  }

  // If no active status and not globally loading, default to "Thought for a few seconds"
  // for the last message's indicator slot. This ensures the space is always occupied.
  return { text: "Thought for a few seconds", type: 'placeholder-thought' };
});

const getStatusIcon = (iconType: string) => {
  switch (iconType) {
    case 'thinking': return SparklesIcon;
    case 'tool': return WrenchScrewdriverIcon;
    case 'sub_agent': return RectangleGroupIcon;
    case 'planning': return LightBulbIcon;
    case 'reflection': return MagnifyingGlassIcon;
    case 'placeholder-thought': return SparklesIcon; // Icon for "Thought for a few seconds"
    case 'default': return SparklesIcon;
    case 'empty': return null;
    default: return SparklesIcon;
  }
};

// Expandable sections state
const expandedItems = ref<{ [key: string]: boolean }>({});
const toggleExpansionForKey = (key: string) => {
  expandedItems.value[key] = !expandedItems.value[key];
};

// Cleanup timer on unmount
onUnmounted(() => {
  clearStatusTimer();
});
</script>

<template>
  <!-- ChatGPT-inspired Ultra-Clean Design -->
  <div ref="messageContainer" class="flex-1 overflow-y-auto">
    
    <!-- Welcome State - ChatGPT Style -->
    <div v-if="messages.length === 0" class="flex items-center justify-center min-h-[60vh] px-6">
      <div class="text-center max-w-md">
        <!-- Simple logo/icon -->
        <div class="w-12 h-12 mx-auto mb-8 bg-black rounded-full flex items-center justify-center">
          <SparklesIconSolid class="h-6 w-6 text-white" />
        </div>
        
        <!-- Clean welcome text -->
        <h1 class="text-2xl font-normal text-gray-900 mb-8">
          How can I help you today?
        </h1>
        
        <!-- Simple suggestion pills -->
        <div class="flex flex-wrap gap-2 justify-center">
          <button 
            v-for="suggestion in suggestions" 
            :key="suggestion"
            @click="$emit('suggestion-click', suggestion)"
            class="px-4 py-2 bg-gray-100 hover:bg-gray-200 rounded-2xl text-sm text-gray-700 transition-colors"
          >
            {{ suggestion }}
          </button>
        </div>
      </div>
    </div>
    
    <!-- Messages - ChatGPT spacing and layout -->
    <div v-else class="py-8">
      <template v-for="(message, messageIndex) in messages" :key="message.id">
        
        <!-- User Message - Right aligned gray bubble -->
        <div v-if="message.role === 'user'" class="mb-6 px-6">
          <div class="flex justify-end">
            <div class="max-w-2xl bg-gray-100 rounded-2xl px-4 py-3">
              <p class="text-gray-900">{{ message && message.content ? message.content : '' }}</p>
            </div>
          </div>
        </div>

        <!-- Assistant Message - Simple left-aligned -->
        <div 
          v-else-if="message.role === 'assistant' && 
                     ( 
                       (messageIndex === messages.length - 1 && (isLoading || activeToolCallInfo || lastMessageStatusContext)) || 
                       message.content || 
                       shouldShowPlan(message) || 
                       shouldShowThinking(message) || 
                       shouldShowReflection(message) || 
                       shouldShowTools(message)
                     )"
          class="mb-6 px-6"
        >
          <!-- Avatar -->
          <div class="flex items-start space-x-4">
            <div class="w-8 h-8 bg-black rounded-full flex items-center justify-center flex-shrink-0">
              <SparklesIconSolid class="h-4 w-4 text-white" />
            </div>
            
            <div class="flex-1 space-y-4">
              
              <!-- This div always reserves space for the last message -->
              <div 
                v-if="messageIndex === messages.length - 1" 
                class="h-8 mb-3" 
              >
                <!-- Actual Status Indicator (content) -->
                <div 
                  v-if="lastMessageStatusContext" 
                  class="flex items-center h-full"
                >
                  <div class="flex items-center space-x-2">
                    <component 
                      :is="getStatusIcon(lastMessageStatusContext.type)" 
                      v-if="getStatusIcon(lastMessageStatusContext.type)" 
                      class="h-4 w-4 text-gray-500 flex-shrink-0" 
                      aria-hidden="true" 
                    />
                    <div 
                      :class="{
                        'status-text-animated': lastMessageStatusContext.type !== 'placeholder-thought',
                        'text-gray-600 text-sm': lastMessageStatusContext.type === 'placeholder-thought' // Default styling for placeholder
                      }"
                      :data-text="lastMessageStatusContext.text"
                    >
                      {{ lastMessageStatusContext.text }}
                    </div>
                  </div>
                </div>
              </div>
              
              <!-- UNCOMMENTED Unified Loop -->
              <template v-for="item in getSortedDisplayItems(message)" :key="item.key">
                <div v-if="item.type === 'planning' && item.data" class="mb-4">
                  <button @click="toggleExpansionForKey(item.key)" class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2">
                    <component :is="expandedItems[item.key] ? ChevronDownIcon : ChevronRightIcon" class="h-3 w-3 mr-1" />
                    <span>Generated a plan</span>
                  </button>
                  <div v-if="expandedItems[item.key]" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                    <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                      <DocumentTextIcon class="h-3 w-3 text-gray-400" />
                      <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Planning</span>
                    </div>
                    <div class="planning-content">
                      <div v-if="item.data.result?.plan_steps && item.data.result.plan_steps.length > 0">
                        <div v-for="(step, index) in item.data.result.plan_steps" :key="index" class="mb-2">
                          <strong>{{ index + 1 }}.</strong> {{ step }}
                        </div>
                      </div>
                      <div v-else-if="item.data.result?.thoughts">
                        {{ item.data.result.thoughts }}
                      </div>
                      <div v-else-if="item.data.text"> 
                        {{ item.data.text }}
                      </div>
                      <div v-else>
                        No planning steps or thoughts recorded.
                      </div>
                    </div>
                  </div>
                </div>

                <div v-if="item.type === 'thinking' && item.data" class="mb-4">
                  <button @click="toggleExpansionForKey(item.key)" class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2">
                    <component :is="expandedItems[item.key] ? ChevronDownIcon : ChevronRightIcon" class="h-3 w-3 mr-1" />
                    <span>Internal Reasoning</span>
                  </button>
                  <div v-if="expandedItems[item.key]" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                    <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                      <LightBulbIcon class="h-3 w-3 text-gray-400" />
                      <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reasoning</span>
                    </div>
                    <div class="thinking-content prose prose-sm text-gray-700">
                      <ul v-if="item.data.result && item.data.result.reasoning_steps && item.data.result.reasoning_steps.length > 0" class="reasoning-steps-list list-none pl-0 space-y-0">
                        <li v-for="(reasoningStep, index) in item.data.result.reasoning_steps" :key="index" class="reasoning-step-item relative pl-8 pb-3">
                          <div v-if="reasoningStep.step" v-html="getMarkedContent(reasoningStep.step)"></div>
                          <div v-if="reasoningStep.rationale" class="mt-1 pl-4 text-xs text-gray-600" v-html="getMarkedContent(reasoningStep.rationale)"></div>
                        </li>
                      </ul>
                      <div v-else v-html="formatThinkingContent(item.data.text || item.data.result?.thoughts || (item.data.status === 'pending' ? 'Processing thoughts...' : 'No reasoning steps available.'))"></div>
                    </div>
                  </div>
                </div>

                <div v-if="item.type === 'tools' && item.data" class="mb-4">
                  <ToolDisplay
                    :grouped-tool-responses="item.data" 
                    :expanded-tools="expandedTools"
                    :sub-agent-timelines="subAgentTimelines"
                    @toggle-tool-expansion="$emit('toggleToolExpansion', $event)"
                    @retry-tool-call="$emit('retryToolCall', $event)"
                    :pretty-print-fn="prettyPrintFn"
                  />
                </div>

                <div 
                  v-if="item.type === 'content' && item.data"
                  class="prose prose-gray max-w-none"
                  v-html="getMarkedContent(String(item.data || ''))"  
                ></div>

                <div v-if="item.type === 'reflection' && item.data" class="mb-4">
                  <button @click="toggleExpansionForKey(item.key)" class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2">
                    <component :is="expandedItems[item.key] ? ChevronDownIcon : ChevronRightIcon" class="h-3 w-3 mr-1" />
                    <span>Reflection</span>
                  </button>
                  <div v-if="expandedItems[item.key]" class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
                    <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
                      <MagnifyingGlassIcon class="h-3 w-3 text-gray-400" />
                      <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">Internal Reflection</span>
                    </div>
                    <div class="reflection-content prose prose-sm">
                      <div v-if="item.data.result?.is_adequate === false" class="mb-2 p-2 bg-yellow-50 border border-yellow-200 rounded-md flex items-center text-yellow-700">
                        <ExclamationTriangleIcon class="h-4 w-4 mr-2 flex-shrink-0" />
                        <span class="text-xs font-medium">Response was refined based on critique.</span>
                      </div>
                      <div v-if="typeof item.data.result?.is_adequate === 'boolean'" class="mb-2 flex items-center text-xs font-medium">
                        <CheckCircleIcon v-if="item.data.result.is_adequate" class="h-4 w-4 mr-1.5 text-green-500 flex-shrink-0" />
                        <XCircleIcon v-else class="h-4 w-4 mr-1.5 text-red-500 flex-shrink-0" />
                        <span :class="item.data.result.is_adequate ? 'text-green-700' : 'text-red-700'">
                          {{ item.data.result.is_adequate ? 'Response deemed adequate' : 'Response deemed inadequate' }}
                        </span>
                      </div>
                      <div v-if="item.data.result?.critique" class="mb-2">
                        <strong class="text-xs text-gray-600">Critique:</strong>
                        <div class="text-gray-700" v-html="getMarkedContent(item.data.result.critique)"></div>
                      </div>
                      <div v-if="item.data.result?.error" class="mb-2 p-2 bg-red-50 border border-red-200 rounded-md text-red-700 text-xs">
                        <strong class="font-medium">Reflection Error:</strong>
                        <div v-html="getMarkedContent(item.data.result.error)"></div>
                      </div>
                      <div v-if="!item.data.result && (item.data.critiqueText || item.data.refinementText)">
                        <div v-if="item.data.critiqueText" class="mb-1">
                           <strong class="text-xs text-gray-600">Reviewing (Critique)...</strong>
                           <div class="text-gray-700" v-html="getMarkedContent(item.data.critiqueText)"></div>
                        </div>
                        <div v-if="item.data.refinementText" class="mt-1">
                           <strong class="text-xs text-gray-600">Reviewing (Refinement)...</strong>
                           <div class="text-gray-700" v-html="getMarkedContent(item.data.refinementText)"></div>
                        </div>
                      </div>
                      <div v-if="!item.data.result && !item.data.critiqueText && !item.data.refinementText" class="text-xs text-gray-500">
                        Reviewing response...
                      </div>
                    </div>
                  </div>
                </div>
              </template>

            </div>
          </div>
        </div>

        <!-- Error Message -->
        <div v-else-if="message.role === 'error'" class="mb-6 px-6">
          <div class="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3">
            <div class="flex items-center gap-2">
              <XCircleIcon class="h-4 w-4" />
              <span class="text-sm">{{ message && message.content ? message.content : '' }}</span>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- Enhanced Loading Indicator with Status Tracking - Single Line -->
    <!-- Only show this when there's no assistant message yet (waiting for first response) -->
    <div v-if="(isLoading || currentDisplayedStatus.text !== '' && currentDisplayedStatus.type !== 'empty') && !messages.some(m => m.role === 'assistant')" class="px-6 mb-6">
      <div class="flex items-start space-x-4">
        <div class="w-8 h-8 bg-black rounded-full flex items-center justify-center flex-shrink-0">
          <SparklesIconSolid class="h-4 w-4 text-white" />
        </div>
        
        <div class="flex-1">
          <!-- Single line status indicator -->
          <div class="flex items-center space-x-3">
            <!-- Status text with character-by-character highlight animation -->
            <div class="status-text-animated">
              {{ currentDisplayedStatus.text || "Processing..." }}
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

/* Focus states */
button:focus-visible {
  @apply outline-none ring-2 ring-offset-2;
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

.status-text-animated {
  position: relative; /* Needed for the ::after pseudo-element */
  font-size: 0.875rem;
  font-weight: 400;
  color: #374151; /* Base text is normally visible */
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  letter-spacing: 0.01em;
  line-height: 1.5;
  /* Ensure no background or direct animation on the parent that would obscure pseudo-element */
}

.status-text-animated::after { 
  content: attr(data-text); /* Use the text from the parent's data-text attribute */
  position: absolute;
  left: 0; 
  top: 0;
  right: 0; /* Ensure it covers the full width of the parent text */
  bottom: 0; /* Ensure it covers the full height */
  pointer-events: none; /* So it doesn't interfere with text selection/events */

  /* Shimmer properties applied to this pseudo-element's text content */
  background: linear-gradient(
    90deg,
    transparent 30%,        /* Fully transparent before highlight */
    rgba(200, 200, 220, 0.8) 45%, /* Lighter, less saturated shimmer (adjust as needed) */
    rgba(230, 230, 255, 0.9) 50%, /* Peak highlight (e.g., very light lavender/white) */
    rgba(200, 200, 220, 0.8) 55%,
    transparent 70%         /* Fully transparent after highlight */
  );
  background-size: 300% 100%; /* Gradient is wider than the element for sweep */
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent; /* Makes this pseudo-element's text transparent, showing its gradient */
  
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

/* Keyframes for the shimmer overlay sweep */
@keyframes status-text-highlight-sweep {
  0% {
    background-position: 150% 0; /* Start highlight off-screen right */
  }
  100% {
    background-position: -150% 0; /* Move highlight off-screen left */
  }
}

.status-text-animated {
  position: relative; /* Needed for the ::after pseudo-element */
  font-size: 0.875rem;
  font-weight: 400;
  color: #374151; /* Base text is normally visible */
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  letter-spacing: 0.01em;
  line-height: 1.5;
  /* Ensure no background or direct animation on the parent that would obscure pseudo-element */
}

.status-text-animated::after { 
  content: attr(data-text); /* Use the text from the parent's data-text attribute */
  position: absolute;
  left: 0; 
  top: 0;
  right: 0; /* Ensure it covers the full width of the parent text */
  bottom: 0; /* Ensure it covers the full height */
  pointer-events: none; /* So it doesn't interfere with text selection/events */

  /* Shimmer properties applied to this pseudo-element's text content */
  background: linear-gradient(
    90deg,
    transparent 30%,        /* Fully transparent before highlight */
    rgba(200, 200, 220, 0.8) 45%, /* Lighter, less saturated shimmer (adjust as needed) */
    rgba(230, 230, 255, 0.9) 50%, /* Peak highlight (e.g., very light lavender/white) */
    rgba(200, 200, 220, 0.8) 55%,
    transparent 70%         /* Fully transparent after highlight */
  );
  background-size: 300% 100%; /* Gradient is wider than the element for sweep */
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent; /* Makes this pseudo-element's text transparent, showing its gradient */
  
  animation: status-text-highlight-sweep 4s linear infinite;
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
