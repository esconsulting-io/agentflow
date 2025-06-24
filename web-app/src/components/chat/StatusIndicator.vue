<script setup lang="ts">
import { computed } from 'vue';
import { useIconSystem } from '@/composables/useIconSystem';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { ChunkStage, ChunkState } from '@/types/enums';

// --- Props ---
const props = defineProps<{
  events: UnifiedTimelineEvent[];
  isMessageComplete: boolean;
  isInitialLoading?: boolean;
}>();

// --- Composables ---
const { resolveIcon } = useIconSystem();

// --- Core Status Logic ---
const statusInfo = computed(() => {
  // 1. Handle initial loading (before any chunks arrive)
  if (props.isInitialLoading || (!props.events.length && !props.isMessageComplete)) {
    return {
      text: "Thinking",
      shouldAnimate: true,
      icon: 'brain'
    };
  }

  // 2. Find active operations (START chunks without corresponding END chunks)
  const activeOperations = getActiveOperations();
  
  // 3. Find latest progress update
  const latestProgress = getLatestProgress();
  
  // 4. Determine status text based on priority
  if (latestProgress) {
    // Progress updates take priority - show the operation that's actively progressing
    return {
      text: latestProgress.call_name,
      shouldAnimate: true,
      icon: latestProgress.icon || 'clock'
    };
  } else if (activeOperations.length > 0) {
    // Show active operations
    const operationText = activeOperations.length === 1 
      ? activeOperations[0]
      : activeOperations.slice(0, 2).join(' and ') + (activeOperations.length > 2 ? '...' : '');
    
    return {
      text: operationText,
      shouldAnimate: true,
      icon: 'gear'
    };
  } else if (props.isMessageComplete) {
    // All complete - static final message
    return {
      text: "Thought for a few seconds",
      shouldAnimate: false,
      icon: 'check_circle'
    };
  } else {
    // Fallback
    return {
      text: "Processing",
      shouldAnimate: true,
      icon: 'clock'
    };
  }
});

const getActiveOperations = (): string[] => {
  const startedCallIds = new Set(
    props.events
      .filter(event => event.stage === ChunkStage.START)
      .map(event => event.call_id)
  );
  
  const endedCallIds = new Set(
    props.events
      .filter(event => event.stage === ChunkStage.END)
      .map(event => event.call_id)
  );
  
  // Active operations are those that started but haven't ended
  const activeCallIds = Array.from(startedCallIds).filter(callId => !endedCallIds.has(callId));
  
  // Get call names for active operations
  return props.events
    .filter(event => event.stage === ChunkStage.START && activeCallIds.includes(event.call_id))
    .map(event => event.call_name)
    .filter(name => name && name !== 'unknown');
};

const getLatestProgress = (): { call_name: string; icon?: string } | null => {
  // Get the most recent progress chunk
  const progressChunks = props.events
    .filter(event => event.stage === ChunkStage.PROGRESS)
    .sort((a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime());
  
  if (progressChunks.length === 0) return null;
  
  const latest = progressChunks[0];
  
  // Only show progress if it's from a currently active operation
  const activeOperations = getActiveOperations();
  const isFromActiveOperation = activeOperations.length > 0; // If we have any active operations, show progress
  
  if (!isFromActiveOperation) return null;
  
  return {
    call_name: latest.call_name,
    icon: latest.display_config?.icon || 'clock'
  };
};

// --- Display Properties ---
const displayText = computed(() => {
  const text = statusInfo.value.text;
  // Remove trailing ellipsis since we add it in template
  return text.endsWith('...') ? text.slice(0, -3) : text;
});

const iconComponent = computed(() => {
  return resolveIcon(statusInfo.value.icon, 'status').component;
});

const shouldShow = computed(() => {
  // Always show when there's meaningful status
  return statusInfo.value.text && statusInfo.value.text !== '';
});
</script>

<template>
  <div v-if="shouldShow" class="status-indicator">
    <div class="flex items-center space-x-2">
      <!-- Status Icon -->
      <component 
        :is="iconComponent" 
        class="h-4 w-4 text-gray-500 flex-shrink-0" 
        aria-hidden="true" 
      />
      
      <!-- Status Text with ChatGPT Animation -->
      <div 
        class="status-text"
        :class="{ 'status-text-animated': statusInfo.shouldAnimate }"
        :data-text="statusInfo.text"
      >
        {{ displayText }}<span v-if="statusInfo.shouldAnimate" class="ellipsis">…</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.status-indicator {
  @apply h-8 mb-3 flex items-center;
}

.status-text {
  @apply text-sm text-gray-600 font-medium;
  position: relative;
}

/* ChatGPT-style shimmer animation */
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

/* Ellipsis for proper typography */
.ellipsis {
  @apply text-gray-400;
}
</style> 