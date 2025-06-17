<script setup lang="ts">
import { computed } from 'vue';
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';

// --- Props ---
const props = defineProps<{
  activeToolCallInfo: { name: string; iconComponent?: any } | null;
  isVisible: boolean;
  // New props for unified loading/status display
  isLoading?: boolean;
  hasAssistantMessages?: boolean;
}>();

// UNIFIED STATUS ICON SYSTEM - Registry-driven
const { getStageDisplayConfig } = useUniversalDisplay();

const getStatusIcon = (iconType: string) => {
  // If backend provided an icon component via tool call info, prefer that
  if (props.activeToolCallInfo?.iconComponent) return props.activeToolCallInfo.iconComponent
  // Fallback: use simple heuristic icons from universal display helper
  const config = getStageDisplayConfig({ stageType: iconType, status: 'running' })
  return config.iconComponent
};

// UNIFIED status context (combining both LoadingIndicator and StatusIndicator logic)
const statusContext = computed(() => {
  // Handle initial loading state (before first assistant message)
  if (props.isLoading && !props.hasAssistantMessages) {
    return { text: "Starting...", type: 'processing' };
  }
  
  // Handle active tool call info (ongoing operations)
  if (props.activeToolCallInfo?.name) {
    const indicatorName = props.activeToolCallInfo.name;
    
    // REGISTRY-DRIVEN: Determine type based on managed stage types
    let type = 'tool'; // default
    
    // Check if the indicator name matches any managed stage
    if (indicatorName.includes('Thinking')) type = 'thinking';
    else if (indicatorName.includes('Planning')) type = 'planning';
    else if (indicatorName.includes('Reflecting')) type = 'reflection';
    else if (indicatorName.includes('Thought for a few seconds')) type = 'default';
    
    return { text: indicatorName.endsWith('...') ? indicatorName : `${indicatorName}...`, type };
  }
  
  // Default empty state
  return { text: "", type: 'empty' };
});

// REGISTRY-DRIVEN animation check
const shouldAnimate = computed(() => {
  const stageTypes = ['thinking', 'planning', 'reflection'];
  return stageTypes.includes(statusContext.value.type) ||
         statusContext.value.type === 'tool' ||
         statusContext.value.type === 'processing';
});

// Display text processing
const displayText = computed(() => {
  const text = statusContext.value.text || '';
  return text.endsWith('...') ? text.slice(0, -3) : text;
});

// Unified visibility logic
const shouldShow = computed(() => {
  return props.isVisible && statusContext.value.text !== '';
});
</script>

<template>
  <!-- Unified Status/Loading Indicator -->
  <div v-if="shouldShow" class="h-8 mb-3">
    <div class="flex items-center h-full">
      <div class="flex items-center space-x-2">
        <component 
          :is="getStatusIcon(statusContext.type)" 
          v-if="getStatusIcon(statusContext.type)" 
          class="h-4 w-4 text-gray-500 flex-shrink-0" 
          aria-hidden="true" 
        />
        <div 
          :class="{ 'status-text-animated': shouldAnimate }"
          :data-text="statusContext.text"
        >
          {{ displayText }}
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* EXACT status text animation from ChatMessageDisplay.vue */
.status-text-animated {
  position: relative;
}

.status-text-animated::before {
  content: attr(data-text);
  position: absolute;
  left: 0; 
  top: 0;
  pointer-events: none;
  background: linear-gradient(
    90deg,
    transparent 0%,
    transparent 35%,
    rgba(59, 130, 246, 0.12) 45%,
    rgba(99, 102, 241, 0.18) 50%,
    rgba(59, 130, 246, 0.12) 55%,
    transparent 65%,
    transparent 100%
  );
  background-size: 400% 100%;
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  animation: chatgpt-shimmer 2s ease-in-out infinite;
}

@keyframes chatgpt-shimmer {
  0% {
    background-position: 200% 0;
  }
  100% {
    background-position: -200% 0;
  }
}

/* Height container styling */
.h-8 {
  height: 2rem;
}
</style> 