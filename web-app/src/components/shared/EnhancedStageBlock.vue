<script setup lang="ts">
import { computed } from 'vue';
import { 
  ChevronDownIcon, 
  ChevronRightIcon
} from '@heroicons/vue/24/outline';
import { 
  getStageConfig, 
  getStageDisplayText, 
  getStageIcon, 
  getStageContentComponent, 
  isStreamingStage,
  isSupportedStage 
} from '@/utils/stageRegistry';

// --- Props ---
const props = defineProps<{
  stageType: string;           // Backend stage type (e.g., 'planning_content', 'reasoning_chunk')
  stageData: any;              // Parsed data for the stage content
  status?: string;             // Stage status for streaming detection
  isExpanded: boolean;         // Expansion state
  customTitle?: string;        // Override default title
  customLabel?: string;        // Override default internal label
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggle'): void;
}>();

// --- Dynamic Configuration ---
const stageConfig = computed(() => getStageConfig(props.stageType));
const isSupported = computed(() => isSupportedStage(props.stageType));
const isStreaming = computed(() => isStreamingStage(props.stageType, props.status));

// --- Dynamic Display Elements ---
const stageIcon = computed(() => getStageIcon(props.stageType));
const stageContentComponent = computed(() => getStageContentComponent(props.stageType));

// --- Dynamic Text ---
const stageTitle = computed(() => {
  if (props.customTitle) return props.customTitle;
  return getStageDisplayText(props.stageType, props.status);
});

const stageLabel = computed(() => {
  if (props.customLabel) return props.customLabel;
  
  // Generate label from stage type
  const config = stageConfig.value;
  if (!config) return 'Internal Process';
  
  switch (props.stageType) {
    case 'planning_content': return 'Internal Planning';
    case 'reasoning_chunk': return 'Internal Reasoning';
    case 'reflection_content': return 'Internal Reflection';
    case 'knowledge_retrieval': return 'Knowledge Retrieval';
    case 'code_analysis': return 'Code Analysis';
    default: return 'Internal Process';
  }
});

// --- Toggle Handler ---
const handleToggle = () => {
  emit('toggle');
};

// --- Props for Content Component ---
const contentProps = computed(() => {
  // Map stage type to appropriate prop name for content component
  switch (props.stageType) {
    case 'planning_content':
      return { planData: props.stageData };
    case 'reasoning_chunk':
      return { reasoningData: props.stageData };
    case 'reflection_content':
      return { reflectionData: props.stageData };
    default:
      return { stageData: props.stageData };
  }
});
</script>

<template>
  <!-- Fallback for unsupported stage types -->
  <div v-if="!isSupported" class="bg-red-50 rounded-lg p-3 border border-red-200">
    <div class="text-sm text-red-700">
      <strong>Unsupported Stage Type:</strong> {{ stageType }}
    </div>
    <div class="text-xs text-red-600 mt-1">
      This stage type is not registered in the stage registry.
    </div>
  </div>

  <!-- EXACT styling from AgentTimelineDisplay.vue stage sections -->
  <div v-else class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
    <!-- EXACT header styling from current implementation -->
    <button 
      @click="handleToggle"
      class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left"
    >
      <component 
        :is="isExpanded ? ChevronDownIcon : ChevronRightIcon" 
        class="h-3 w-3 mr-1" 
      />
      <span :class="{ 'status-text-animated': isStreaming }">{{ stageTitle }}</span>
    </button>
    
    <!-- EXACT content area styling from current implementation -->
    <div v-if="isExpanded" class="space-y-2">
      <!-- EXACT stage header with dynamic icon -->
      <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
        <component :is="stageIcon" class="h-3 w-3 text-gray-400" />
        <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">{{ stageLabel }}</span>
      </div>
      
      <!-- DYNAMIC content component based on stage type -->
      <div class="text-sm text-gray-800 prose prose-sm break-words">
        <component 
          :is="stageContentComponent" 
          v-bind="contentProps"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
/* EXACT styling preservation from AgentTimelineDisplay.vue */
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

/* EXACT animated ellipsis from AgentTimelineDisplay.vue */
.animated-ellipsis {
  display: inline-block;
}

.animated-ellipsis::after {
  content: "";
  animation: ellipsis 1.5s infinite;
}

/* Status text animated for consistent ellipsis display */
.status-text-animated {
  position: relative;
}

.status-text-animated::after {
  content: "";
  position: absolute;
  left: 100%;
  animation: ellipsis 1.5s infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  25% { content: "."; }
  50% { content: ".."; }
  75% { content: "..."; }
  100% { content: ""; }
}
</style> 