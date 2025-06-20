<script setup lang="ts">
import { computed, ref } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import type { DisplayConfig } from '@/types/api/universal-types';
import { ChunkStage, ExecutionType, ChunkStatus, ChunkState } from '@/types/enums';
import { getMarkedContent } from '@/utils/markdown';
import { useIconSystem } from '@/composables/useIconSystem';
import { 
  CheckCircleIcon,
  CodeBracketIcon,
  DocumentTextIcon,
  XCircleIcon,
  ClockIcon,

  ChevronDownIcon,
  ChevronRightIcon
} from '@heroicons/vue/24/outline';

// --- Composables ---
const { resolveIcon } = useIconSystem();

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

// --- DisplayConfig Processing ---
const displayConfig = computed((): DisplayConfig | null => {
  if (!props.event?.display_config) return null;
  return {
    ...props.event.display_config,
    component_type: props.event.display_config.component_type as DisplayConfig['component_type'],
    accent_color: props.event.display_config.accent_color as DisplayConfig['accent_color'],
  };
});

// --- Content Processing - Clean Backend Direct Access ---
const rawContent = computed(() => props.event?.content);

const isStringContent = computed(() => typeof rawContent.value === 'string');
const isObjectContent = computed(() => typeof rawContent.value === 'object' && rawContent.value !== null);

// Display content based on type
const displayContent = computed(() => {
  if (isStringContent.value) {
    return rawContent.value as string;
  }
  
  if (isObjectContent.value) {
    // Pretty format JSON objects
    return JSON.stringify(rawContent.value, null, 2);
  }
  
  return '';
});

// Check for specific content types based on stage
const isToolRequest = computed(() => {
  return props.event?.stage === ChunkStage.INPUT && isObjectContent.value;
});

const isToolResponse = computed(() => {
  return (props.event?.stage === ChunkStage.RESULT || props.event?.stage === ChunkStage.CONTENT) && 
         isObjectContent.value;
});

const isProgressContent = computed(() => {
  return props.event?.stage === ChunkStage.PROGRESS;
});

const isErrorContent = computed(() => {
  return props.event?.stage === ChunkStage.ERROR;
});

// --- Content Type Detection ---
const contentType = computed(() => {
  if (isProgressContent.value) return 'progress';
  if (isToolRequest.value) return 'request';
  if (isToolResponse.value) return 'response';
  if (isErrorContent.value) return 'error';
  if (isStringContent.value) return 'text';
  if (isObjectContent.value) return 'json';
  return 'empty';
});

// --- Backend-Driven Display Properties ---
const backendTitle = computed(() => {
  return displayConfig.value?.title;
});

const shouldShowHeader = computed(() => {
  // Show header if backend hasn't explicitly disabled it AND we have content that needs a header
  return displayConfig.value?.show_header !== false && (isObjectContent.value || isErrorContent.value);
});

const shouldShowExpandable = computed(() => {
  return displayConfig.value?.expandable !== false && 
         (isObjectContent.value || displayContent.value.length > 200);
});

// Simple expansion logic - follow backend instructions
const isExpanded = ref(displayConfig.value?.start_expanded === true);

// --- Status-Based Styling for JSON Headers ---
const getStatusBasedStyling = computed(() => {
  const status = props.event?.status;
  const state = props.event?.state;
  
  if (status === ChunkStatus.ERROR || isErrorContent.value) {
    return {
      headerBg: 'bg-gradient-to-r from-red-50 to-pink-50',
      headerBorder: 'border-red-200',
      textColor: 'text-red-700',
      iconColor: 'text-red-500'
    };
  } else if (status === ChunkStatus.SUCCESS || isToolResponse.value) {
    return {
      headerBg: 'bg-gradient-to-r from-green-50 to-emerald-50', 
      headerBorder: 'border-green-200',
      textColor: 'text-green-700',
      iconColor: 'text-green-500'
    };
  } else if (state === ChunkState.ACTIVE || state === ChunkState.PENDING) {
    return {
      headerBg: 'bg-gradient-to-r from-blue-50 to-indigo-50',
      headerBorder: 'border-blue-200', 
      textColor: 'text-blue-700',
      iconColor: 'text-blue-500'
    };
  } else {
    // Default neutral styling (for inputs, etc.)
    return {
      headerBg: 'bg-gradient-to-r from-gray-50 to-slate-50',
      headerBorder: 'border-gray-200',
      textColor: 'text-gray-700', 
      iconColor: 'text-gray-500'
    };
  }
});

// --- Icon Selection ---
const getHeaderIcon = computed(() => {
  // First priority: Use backend-provided icon
  if (displayConfig.value?.icon) {
    const resolvedIcon = resolveIcon(displayConfig.value.icon, 'tool');
    return resolvedIcon.component;
  }
  
  // Fallback to content-type based icons
  if (isErrorContent.value) return XCircleIcon;
  if (isToolResponse.value) return CheckCircleIcon;
  if (isToolRequest.value) return DocumentTextIcon;
  if (isProgressContent.value) return ClockIcon;
  return CodeBracketIcon; // Default for JSON content
});

const toggleExpanded = () => {
  isExpanded.value = !isExpanded.value;
};
</script>

<template>
  <div class="structured-content">
    <!-- Content Display -->
    <div class="content-body">
      <!-- Text Content -->
      <div 
        v-if="contentType === 'text'"
        class="prose prose-sm max-w-none"
        v-html="getMarkedContent(displayContent)"
      >
      </div>

      <!-- JSON/Object Content with Unified Backend-Driven Header -->
      <div v-else-if="contentType === 'json' || isObjectContent" class="json-display">
        <div class="bg-white rounded-xl border border-gray-200 overflow-hidden">
          <!-- Single Unified Header (Backend Title + Icon + Expand) -->
          <div 
            v-if="shouldShowHeader"
            class="px-4 py-2 border-b"
            :class="[getStatusBasedStyling.headerBg, getStatusBasedStyling.headerBorder]"
          >
            <div class="flex items-center justify-between">
              <div class="flex items-center space-x-2">
                <component 
                  :is="getHeaderIcon"
                  class="w-4 h-4 flex-shrink-0"
                  :class="getStatusBasedStyling.iconColor"
                />
                <span 
                  class="text-xs font-semibold uppercase tracking-wide"
                  :class="getStatusBasedStyling.textColor"
                >
                  {{ backendTitle || 'Data' }}
                </span>
              </div>
              
              <!-- Expand/Collapse Button -->
              <button 
                v-if="shouldShowExpandable"
                @click="toggleExpanded"
                class="flex items-center gap-1 text-xs hover:opacity-70 transition-opacity"
                :class="getStatusBasedStyling.textColor"
              >
                <component 
                  :is="isExpanded ? ChevronDownIcon : ChevronRightIcon"
                  class="w-4 h-4"
                />
                {{ isExpanded ? 'Collapse' : 'Expand' }}
              </button>
            </div>
          </div>
          
          <!-- JSON Content -->
          <div 
            v-if="!shouldShowExpandable || isExpanded"
            class="p-4"
          >
            <div class="bg-gray-50 border border-gray-200 rounded-lg p-3 max-h-96 overflow-y-auto">
              <pre class="text-sm text-gray-800 whitespace-pre-wrap break-words font-mono"><code>{{ displayContent }}</code></pre>
            </div>
          </div>
        </div>
      </div>

      <!-- Error Content with Status Styling -->
      <div v-else-if="contentType === 'error'" class="error-display">
        <div class="bg-white rounded-xl border border-red-200 overflow-hidden">
          <div 
            v-if="shouldShowHeader"
            class="px-4 py-2 border-b"
            :class="[getStatusBasedStyling.headerBg, getStatusBasedStyling.headerBorder]"
          >
            <div class="flex items-center space-x-2">
              <XCircleIcon class="w-4 h-4 flex-shrink-0 text-red-500" />
              <span class="text-xs font-semibold text-red-700 uppercase tracking-wide">
                {{ backendTitle || 'Error' }}
              </span>
            </div>
          </div>
          <div class="p-4">
            <div class="bg-red-50 border border-red-200 rounded-lg p-3 text-sm text-red-900">
              {{ displayContent }}
            </div>
          </div>
        </div>
      </div>

      <!-- Empty Content -->
      <div v-else-if="contentType === 'empty'" class="empty-display">
        <div class="text-gray-500 text-sm italic">No content</div>
      </div>

      <!-- Fallback Display -->
      <div v-else class="fallback-display">
        <div class="text-gray-600 text-sm">{{ displayContent }}</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.structured-content {
  @apply w-full;
}

.content-body {
  @apply transition-all duration-200 ease-in-out;
}

.prose {
  @apply text-gray-700 leading-relaxed;
}

.prose :deep(h1) { 
  @apply text-lg font-semibold text-gray-900 mb-2 mt-0;
}

.prose :deep(h2) { 
  @apply text-base font-semibold text-gray-900 mb-2 mt-3;
}

.prose :deep(h3) { 
  @apply text-sm font-semibold text-gray-900 mb-1 mt-2;
}

.prose :deep(p) { 
  @apply mb-2 leading-relaxed;
}

.prose :deep(ul), .prose :deep(ol) { 
  @apply mb-3 pl-4;
}

.prose :deep(li) { 
  @apply mb-1;
}

.prose :deep(code:not(.hljs)) { 
  @apply bg-gray-100 text-gray-800 px-1 py-0.5 rounded text-xs font-mono;
}

.prose :deep(pre.hljs) {
  @apply bg-gray-50 border border-gray-200 rounded-lg p-3 text-xs font-mono overflow-x-auto;
}

.json-display {
  @apply w-full;
}

.json-display pre {
  @apply font-mono text-xs leading-relaxed;
}

.json-display code {
  @apply text-gray-800;
}

.error-display {
  @apply w-full;
}

.empty-display, .fallback-display {
  @apply w-full;
}
</style> 