<script setup lang="ts">
import { computed, ref } from 'vue';
import { useIconSystem } from '@/composables/useIconSystem';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { ChunkStage } from '@/types/enums';
import { ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  events: UnifiedTimelineEvent[];
  isMessageComplete: boolean;
  isInitialLoading?: boolean;
}>();

// --- Composables ---
const { resolveIcon } = useIconSystem();

// --- Expansion State ---
const isExpanded = ref(false);

const toggleExpansion = () => {
  isExpanded.value = !isExpanded.value;
};

// --- Core Status Logic (Backend-Driven) ---
const statusInfo = computed(() => {
  // 1. Handle initial loading (before any chunks arrive)
  if (props.isInitialLoading || (!props.events.length && !props.isMessageComplete)) {
    return {
      text: "Thinking",
      shouldAnimate: true,
      icon: null // No icon until backend provides one
    };
  }

  // 2. Find active operations (START chunks without corresponding END chunks)
  const activeOperations = getActiveOperations();
  
  // 3. Find latest progress update
  const latestProgress = getLatestProgress();
  
  // 4. Determine status text and icon from backend data
  if (latestProgress) {
    // Progress updates take priority - use backend progress info
    return {
      text: latestProgress.call_name,
      shouldAnimate: true,
      icon: latestProgress.icon // Backend-provided icon
    };
  } else if (activeOperations.length > 0) {
    // Show active operations using backend info
    const operationText = activeOperations.length === 1 
      ? activeOperations[0].call_name
      : activeOperations.slice(0, 2).map(op => op.call_name).join(' and ') + (activeOperations.length > 2 ? '...' : '');
    
    // Use icon from most recent active operation
    const mostRecentOperation = activeOperations[activeOperations.length - 1];
    
    return {
      text: operationText,
      shouldAnimate: true,
      icon: mostRecentOperation.icon // Backend-provided icon
    };
  } else {
    // All complete - look for completion icon from latest END chunk
    const endChunks = props.events.filter(event => event.stage === ChunkStage.END);
    const latestEndChunk = endChunks[endChunks.length - 1];
    
    return {
      text: "Thought for a few seconds",
      shouldAnimate: false,
      icon: latestEndChunk?.display_config?.icon || 'check_circle' // Backend-provided or fallback
    };
  }
});

// --- Helper Functions ---
const getActiveOperations = (): Array<{ call_name: string; icon?: string }> => {
  const startedCalls = new Map<string, { call_name: string; icon?: string }>();
  const endedCallIds = new Set<string>();
  
  // Track started operations with their backend info
  props.events
    .filter(event => event.stage === ChunkStage.START)
    .forEach(event => {
      startedCalls.set(event.call_id, {
        call_name: event.call_name,
        icon: event.display_config?.icon
      });
    });
  
  // Track ended operations
  props.events
    .filter(event => event.stage === ChunkStage.END)
    .forEach(event => {
      endedCallIds.add(event.call_id);
    });
  
  // Return operations that started but haven't ended
  return Array.from(startedCalls.entries())
    .filter(([callId]) => !endedCallIds.has(callId))
    .map(([_, operationInfo]) => operationInfo)
    .filter(op => op.call_name && op.call_name !== 'unknown');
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
  const isFromActiveOperation = activeOperations.length > 0;
  
  if (!isFromActiveOperation) return null;
  
  return {
    call_name: latest.call_name,
    icon: latest.display_config?.icon
  };
};

// --- Display Properties ---
const displayText = computed(() => {
  const text = statusInfo.value.text;
  // Remove trailing ellipsis since we add it in template
  return text.endsWith('...') ? text.slice(0, -3) : text;
});

const iconComponent = computed(() => {
  const iconSpec = statusInfo.value.icon;
  if (!iconSpec) {
    // No icon provided by backend
    return null;
  }
  
  return resolveIcon(iconSpec, 'status').component;
});

const shouldShow = computed(() => {
  // Always show when there's meaningful status or events to expand
  return (statusInfo.value.text && statusInfo.value.text !== '') || props.events.length > 0;
});

const hasExpandableContent = computed(() => {
  // Show expand button if there are timeline events to show
  return props.events.length > 0;
});
</script>

<template>
  <div v-if="shouldShow" class="status-indicator">
    <!-- Status Header (Always Visible) -->
    <div 
      class="status-header"
      :class="{ 'expandable': hasExpandableContent }"
      @click="hasExpandableContent ? toggleExpansion() : undefined"
    >
      <div class="status-content">
        <!-- Status Icon (only if backend provided one and not in completed static state) -->
        <component 
          v-if="iconComponent && statusInfo.shouldAnimate"
          :is="iconComponent" 
          class="status-icon" 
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
      
      <!-- Expand/Collapse Icon -->
      <button 
        v-if="hasExpandableContent"
        class="expand-button"
        @click.stop="toggleExpansion"
        aria-label="Toggle timeline details"
      >
        <ChevronDownIcon 
          v-if="isExpanded" 
          class="expand-icon" 
        />
        <ChevronRightIcon 
          v-else
          class="expand-icon"
        />
      </button>
    </div>
    
    <!-- Expandable Timeline Content -->
    <div 
      v-if="hasExpandableContent && isExpanded" 
      class="timeline-content"
    >
      <slot name="timeline-content">
        <!-- Timeline content will be inserted here -->
      </slot>
    </div>
  </div>
</template>

<style scoped>
.status-indicator {
  margin-bottom: var(--space-3);
}

.status-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: calc(var(--space-8));
  padding-right: var(--space-1);
}

.status-header.expandable {
  cursor: pointer;
  transition: background-color 0.15s ease;
  border-radius: var(--radius-md);
  padding-left: var(--space-2);
  padding-right: var(--space-2);
  margin-left: calc(-1 * var(--space-2));
  margin-right: calc(-1 * var(--space-2));
}

.status-header.expandable:hover {
  background-color: var(--bg-hover);
}

.status-content {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex: 1;
}

.status-icon {
  width: var(--size-3); /* 12px - explicit small size */
  height: var(--size-3);
  color: var(--text-tertiary);
  flex-shrink: 0;
}

.status-text {
  font-size: var(--text-sm);
  color: var(--text-tertiary); /* Changed from text-secondary to text-tertiary for fainter appearance */
  font-weight: var(--font-medium);
  position: relative;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'SF Pro Text', 'Helvetica Neue', Helvetica, system-ui, sans-serif;
  letter-spacing: -0.01em;
  line-height: 1.4;
}

.expand-button {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 1.5rem;
  height: 1.5rem;
  border-radius: var(--radius-sm);
  transition: background-color 0.15s ease;
  color: var(--text-tertiary);
}

.expand-button:hover {
  background-color: var(--bg-hover);
  color: var(--text-secondary);
}

.expand-icon {
  width: 1rem;
  height: 1rem;
}

.timeline-content {
  margin-top: var(--space-3);
  padding-top: var(--space-3);
  border-top: 1px solid var(--border-subtle);
}

/* ChatGPT-style shimmer animation using design tokens */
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
  animation: chatgpt-shimmer var(--duration-ellipsis) ease-in-out infinite;
}

@keyframes chatgpt-shimmer {
  0% {
    background-position: -400% 0;
  }
  100% {
    background-position: 400% 0;
  }
}

.ellipsis {
  opacity: 0.7;
}
</style> 