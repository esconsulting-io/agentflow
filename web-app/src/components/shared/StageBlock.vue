<script setup lang="ts">
import { computed } from 'vue';
import { 
  ChevronDownIcon, 
  ChevronRightIcon,
  DocumentTextIcon,
  LightBulbIcon,
  MagnifyingGlassIcon
} from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  stageType: string;           // 'planning' | 'thinking' | 'reflection' 
  stageTitle: string;          // Display text like "Generated a plan"
  stageLabel?: string;         // Internal label like "Internal Planning"
  isExpanded: boolean;         // Expansion state
  defaultExpanded?: boolean;   // Default expansion state
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggle'): void;
}>();

// --- Stage Icon Mapping ---
const stageIcon = computed(() => {
  switch (props.stageType) {
    case 'planning': return DocumentTextIcon;
    case 'thinking': return LightBulbIcon;
    case 'reflection': return MagnifyingGlassIcon;
    default: return DocumentTextIcon;
  }
});

// --- Stage Label Generation ---
const stageLabel = computed(() => {
  if (props.stageLabel) return props.stageLabel;
  
  switch (props.stageType) {
    case 'planning': return 'Internal Planning';
    case 'thinking': return 'Internal Reasoning';
    case 'reflection': return 'Internal Reflection';
    default: return 'Internal Process';
  }
});

// --- Toggle Handler ---
const handleToggle = () => {
  emit('toggle');
};
</script>

<template>
  <!-- EXACT styling from AgentTimelineDisplay.vue stage sections -->
  <div class="bg-gray-50/70 rounded-lg p-3 border border-gray-100/50">
    <!-- EXACT header styling from current implementation -->
    <button 
      @click="handleToggle"
      class="flex items-center text-sm text-gray-500 hover:text-gray-700 mb-2 w-full text-left"
    >
      <component 
        :is="isExpanded ? ChevronDownIcon : ChevronRightIcon" 
        class="h-3 w-3 mr-1" 
      />
      <span>{{ stageTitle }}</span>
    </button>
    
    <!-- EXACT content area styling from current implementation -->
    <div v-if="isExpanded" class="space-y-2">
      <!-- EXACT stage header with icon -->
      <div class="flex items-center space-x-2 mb-2 pb-2 border-b border-gray-200/50">
        <component :is="stageIcon" class="h-3 w-3 text-gray-400" />
        <span class="text-xs font-medium text-gray-500 uppercase tracking-wide">{{ stageLabel }}</span>
      </div>
      
      <!-- Content slot for stage-specific content -->
      <div class="text-sm text-gray-800 prose prose-sm break-words">
        <slot name="content" />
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
</style> 