<script setup lang="ts">
// Import necessary types (ensure these are exported from useChatState.ts or a dedicated types file)
import type { GroupedToolResponse } from '@/composables/useChatState';
import type { DisplayConfig } from '@/types/api/universal-types';
// Import tool call helpers for standardized format handling
import { 
  getToolCallData
} from '@/utils/toolCallHelpers';
// Import Icons needed for display
import {
  ChevronDownIcon,
  ChevronRightIcon
} from '@heroicons/vue/24/outline';
// Import the unified timeline component
import UnifiedTimeline from '@/components/shared/timeline/UnifiedTimeline.vue';
// Import the new ToolProgressDisplay component
import ToolProgressDisplay from './ToolProgressDisplay.vue';
// Import the unified display system
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { computed } from 'vue';
import { getStatusDisplay } from '@/types/status';

// --- Props ---
const props = defineProps<{
  groupedResponses: GroupedToolResponse[];
  expandedTools: { [key: string]: boolean };
  subAgentTimelines?: Record<string, {
    events: Array<UnifiedTimelineEvent>; // Now uses the unified timeline event
    status: 'in_progress' | 'completed' | 'error';
  }>;
  prettyPrintFn: (data: any) => string;
  displayConfig?: DisplayConfig; // Optional DisplayConfig from backend
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleToolExpansion', groupId: string): void;
}>();

// --- DisplayConfig Support ---
const enhancedToolClasses = computed(() => {
  const baseClasses = 'space-y-3 font-sans';
  
  if (!props.displayConfig) return baseClasses;
  
  // Add subtle enhancements based on DisplayConfig
  let additionalClasses = '';
  if (props.displayConfig.priority === 'high') {
    additionalClasses = ' tool-high-priority';
  } else if (props.displayConfig.priority === 'low') {
    additionalClasses = ' tool-low-priority';
  }
  
  return baseClasses + additionalClasses;
});

// Removed legacy timeline section state - no longer needed with unified system

// --- Local Functions ---
const toggleProgressExpansion = (tool: any) => {
  if (tool.progress) {
    tool.progress.is_expanded = !tool.progress.is_expanded;
  }
};

// UNIFIED ICON SYSTEM - Replaces all hardcoded mappings
const { getToolDisplayConfig } = useUniversalDisplay();

// Single function replaces 20+ lines of hardcoded mappings
const getToolIcon = (iconName: string | null | undefined, itemType?: string) => {
    const config = getToolDisplayConfig({
        icon: iconName,
        itemType
    });
    return config.iconComponent;
};

// UNIFIED STATUS SYSTEM - Backend-driven status display
const getUnifiedStatusBadge = (status: string | undefined) => {
  const config = getStatusDisplay(status || 'pending');
  return {
    text: config.text,
    classes: config.badgeClasses,
    isAnimated: config.isAnimated
  };
};

const getFormattedResult = (result: any): string => {
  // Backend provides all display text - no hardcoded fallbacks
  return formatResult(result);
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

// Helper to get formatted arguments from enriched tool call
const getToolArgumentsForDisplay = (tool: any): any => {
  // If tool has enrichedToolCall, use it with our helper
  if (tool.enrichedToolCall) {
    return getToolCallData(tool.enrichedToolCall).arguments;
  }
  // Fall back to existing arguments field
  return tool.arguments;
};

// Removed legacy timeline event filtering - unified system handles this internally

</script>

<template>
  <!-- Enhanced ChatGPT-inspired tool display with DisplayConfig support -->
  <div :class="enhancedToolClasses">
    <!-- DisplayConfig enhanced header (only shows if backend provides it) -->
    <div v-if="displayConfig?.title" class="mb-3 p-2 bg-blue-50 border border-blue-200 rounded text-xs">
      <strong>{{ displayConfig.title }}</strong>
      <span v-if="displayConfig.description" class="ml-2 text-gray-600">{{ displayConfig.description }}</span>
    </div>
    <template v-for="group in groupedResponses" :key="group.id">
      <div class="bg-white rounded-xl border border-gray-200 shadow-sm hover:shadow-md transition-all duration-150 overflow-hidden group/tool">
        
        <!-- Enhanced Tool header -->
        <button
          @click.stop="() => { 
            emit('toggleToolExpansion', group.id); 
          }"
          class="w-full flex items-center justify-between p-4 text-left hover:bg-gradient-to-r hover:from-gray-50 hover:to-gray-100 transition-all duration-150 group/header"
        >
          <div class="flex items-center space-x-3 flex-1">
            <!-- Tool Icon - UNIFIED SYSTEM -->
            <div class="flex-shrink-0">
              <component 
                :is="getToolIcon(group.icon, group.type)" 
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
              
              <!-- Status Badge - UNIFIED SYSTEM -->
              <span class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium transition-all duration-200 flex-shrink-0"
                    :class="getUnifiedStatusBadge(group.status).classes">
                {{ getUnifiedStatusBadge(group.status).text }}<span v-if="getUnifiedStatusBadge(group.status).isAnimated" class="animated-ellipsis"></span>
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
            <!-- Sub-agent timeline events - everything is part of the timeline -->
            <template v-if="props.subAgentTimelines">
              <template v-for="(timeline, timelineKey) in props.subAgentTimelines" :key="timelineKey">
                <div v-if="timelineKey === group.subAgentCall.tool_call_id || timelineKey === group.id">
                  <UnifiedTimeline 
                    :events="timeline.events"
                    :allowCollapsing="true"
                  />
                </div>
              </template>
            </template>
            
            <!-- No separate Result section - everything flows in timeline -->
          </div>
          
          <!-- Enhanced Regular tool execution details -->
          <div v-if="group.type === 'tool'" class="p-4">
            <!-- Single call - enhanced display -->
            <template v-if="group.calls.length === 1">
              <template v-for="tool in group.calls" :key="tool.execution_id">
                <div class="space-y-4">
                  
                  <!-- Enhanced Arguments -->
                  <div v-if="getToolArgumentsForDisplay(tool) && Object.keys(getToolArgumentsForDisplay(tool)).length > 0" 
                       class="bg-white rounded-xl border border-gray-200 overflow-hidden">
                    <div class="bg-gradient-to-r from-gray-50 to-gray-100 px-4 py-2 border-b border-gray-200">
                      <div class="flex items-center space-x-2">
                        <span class="text-xs font-semibold text-gray-700 uppercase tracking-wide">Arguments</span>
                      </div>
                    </div>
                    <div class="p-4">
                      <pre class="w-full text-sm text-gray-800 bg-transparent whitespace-pre-wrap break-all font-mono"><code>{{ props.prettyPrintFn(getToolArgumentsForDisplay(tool)) }}</code></pre>
                    </div>
                  </div>
                  
                  <!-- Tool Progress Display (chronologically positioned) -->
                  <ToolProgressDisplay 
                    v-if="tool.progress && tool.progress.phases"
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
                      <div class="p-3 rounded-lg border bg-gray-50 border-gray-200 max-h-96 overflow-y-auto">
                        <pre class="text-sm text-gray-700 whitespace-pre-wrap break-words font-mono">{{ getFormattedResult(tool.result) }}</pre>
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
                             :is="getToolIcon(tool.icon || group.icon, 'tool')" 
                             class="h-4 w-4 transition-all duration-200"
                             :class="getUnifiedStatusBadge(tool.status).classes.split(' ').find(c => c.startsWith('text-')) || 'text-gray-600'"
                           />
                         </div>
                        <span class="text-xs font-medium px-2 py-0.5 rounded-full transition-all duration-200"
                              :class="getUnifiedStatusBadge(tool.status).classes">
                          {{ getUnifiedStatusBadge(tool.status).text }}<span v-if="getUnifiedStatusBadge(tool.status).isAnimated" class="animated-ellipsis"></span>
                        </span>
                      </div>
                    </div>
                    
                                         <!-- Enhanced Call content -->
                     <div class="p-4 space-y-4">
                       
                       <!-- Arguments -->
                       <div v-if="getToolArgumentsForDisplay(tool) && Object.keys(getToolArgumentsForDisplay(tool)).length > 0">
                         <div class="text-xs font-semibold text-gray-600 mb-2">
                           Arguments
                         </div>
                         <div class="bg-gray-50 rounded-lg p-3 border border-gray-200">
                           <pre class="text-sm font-mono text-gray-700 whitespace-pre-wrap break-words">{{ props.prettyPrintFn(getToolArgumentsForDisplay(tool)) }}</pre>
                         </div>
                       </div>
                       
                       <!-- Tool Progress Display (chronologically positioned) -->
                       <ToolProgressDisplay 
                         v-if="tool.progress && tool.progress.phases"
                         :progress="tool.progress"
                         :tool-name="tool.name"
                         @toggle-expansion="toggleProgressExpansion(tool)"
                       />

                       <!-- Result with JSON formatting and scroll -->
                      <div v-if="tool.result !== undefined && tool.result !== null">
                        <div class="text-xs font-semibold text-gray-600 mb-2">
                           Result
                         </div>
                         <div class="p-3 rounded-lg border bg-gray-50 border-gray-200 max-h-96 overflow-y-auto">
                           <pre class="text-sm text-gray-700 whitespace-pre-wrap break-words font-mono">{{ getFormattedResult(tool.result) }}</pre>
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

/* DisplayConfig enhancements for tool display */
.tool-high-priority {
  @apply ring-1 ring-blue-200 rounded-lg p-2;
}

.tool-low-priority {
  @apply opacity-80;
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
