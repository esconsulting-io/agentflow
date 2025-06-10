<script setup lang="ts">
import { computed, ref } from 'vue';
import type { ToolProgressState, ToolPhase, VisualTreatment } from '@/types/api';
import { useUniversalDisplay } from '@/composables/useUniversalDisplay';
import {
  CheckCircleIcon,
  XCircleIcon,
  ClockIcon,
  ChevronDownIcon,
  ChevronRightIcon,
  PlayIcon,
  ExclamationTriangleIcon,
  SparklesIcon,
  LinkIcon
} from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  progress: ToolProgressState;
  toolName: string;
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'toggleExpansion'): void;
}>();

// --- Computed Properties ---
const currentPhase = computed(() => {
  if (!props.progress.current_phase) return null;
  return props.progress.phases.find(p => p.phase === props.progress.current_phase);
});

const totalPhases = computed(() => props.progress.phases.length);
const completedPhases = computed(() => props.progress.phases.filter(p => p.status === 'completed').length);
const hasFailures = computed(() => props.progress.phases.some(p => p.status === 'failed'));

const progressSummary = computed(() => {
  if (hasFailures.value) {
    return 'with errors';
  }
  if (currentPhase.value) {
    return 'in progress';
  }
  return 'Done';
});

// Add unified status badge configuration
const { getStatusBadge } = useUniversalDisplay();
const statusBadgeConfig = computed(() => getStatusBadge(overallStatus.value, 'tool'));

const progressPercentage = computed(() => {
  if (totalPhases.value === 0) return 0;
  return Math.round((completedPhases.value / totalPhases.value) * 100);
});

const overallStatus = computed(() => {
  if (hasFailures.value) return 'failed';
  if (currentPhase.value) return 'running';
  if (completedPhases.value === totalPhases.value && totalPhases.value > 0) return 'completed';
  return 'pending';
});

// --- Helper Functions ---
const getPhaseIcon = (phase: ToolPhase) => {
  switch (phase.visual) {
    case 'success': return CheckCircleIcon;
    case 'error': return XCircleIcon;
    case 'active': return PlayIcon;
    case 'warning': return ExclamationTriangleIcon;
    case 'info': return SparklesIcon;
    default: return ClockIcon;
  }
};

const getPhaseIconColor = (visual: VisualTreatment) => {
  switch (visual) {
    case 'success': return 'text-emerald-600';
    case 'error': return 'text-red-600';
    case 'active': return 'text-blue-600 animate-pulse';
    case 'info': return 'text-blue-600';
    case 'warning': return 'text-amber-600';
    case 'neutral': return 'text-gray-400';
    default: return 'text-gray-400';
  }
};

const getPhaseStatusColor = (phase: ToolPhase) => {
  // Consistent neutral styling for all phases
  return 'bg-gray-50 border-gray-200';
};

const getPhaseEmoji = (phaseName: string) => {
  // No emojis - clean professional display
  return '';
};

const formatDuration = (durationMs?: number) => {
  if (!durationMs) return '';
  if (durationMs < 1000) return `${durationMs} ms`;
  if (durationMs < 60000) return `${(durationMs / 1000).toFixed(1)} s`;
  return `${Math.floor(durationMs / 60000)} m ${Math.floor((durationMs % 60000) / 1000)} s`;
};

const formatMetadata = (metadata: Record<string, any>) => {
  const items = [];
  
  // Clean metadata formatting without emojis
  if (metadata.iteration_count !== undefined) {
    items.push(`Iteration ${metadata.iteration_count}`);
  }
  if (metadata.results_count !== undefined) {
    items.push(`${metadata.results_count} results`);
  }
  if (metadata.quality_score !== undefined) {
    const score = metadata.quality_score;
    items.push(`Quality: ${(score * 100).toFixed(0)}%`);
  }
  if (metadata.gaps_count !== undefined) {
    items.push(`${metadata.gaps_count} gaps found`);
  }
  if (metadata.sources_count !== undefined) {
    items.push(`${metadata.sources_count} sources`);
  }
  if (metadata.error_details) {
    items.push(`Error: ${metadata.error_details}`);
  }
  
  return items;
};

const extractWebsiteLinks = (message: string): Array<{url: string, domain: string}> => {
  const urlRegex = /https?:\/\/[^\s]+/gi;
  const urls = message.match(urlRegex) || [];
  return urls.map(url => ({
    url,
    domain: new URL(url).hostname.replace('www.', '')
  })).slice(0, 3); // Limit to 3 links
};

const getStatusIndicator = () => {
  switch (overallStatus.value) {
    case 'completed':
      return { icon: CheckCircleIcon, class: 'text-emerald-600' };
    case 'failed':
      return { icon: ExclamationTriangleIcon, class: 'text-red-600' };
    case 'running':
      return { icon: PlayIcon, class: 'text-blue-600 animate-pulse' };
    default:
      return { icon: ClockIcon, class: 'text-gray-400' };
  }
};
</script>

<template>
  <div class="bg-white rounded-xl border border-gray-200 shadow-sm hover:shadow-md transition-all duration-200 overflow-hidden font-sans">
    <!-- Enhanced Progress Header -->
    <button
      @click="emit('toggleExpansion')"
      class="w-full flex items-center justify-between p-4 text-left hover:bg-gray-50 transition-all duration-200 group"
    >
      <div class="flex items-center space-x-4 flex-1">
        <!-- Status Indicator -->
        <div class="flex items-center justify-center">
          <component 
            :is="getStatusIndicator().icon"
            class="h-5 w-5 transition-all duration-200"
            :class="getStatusIndicator().class"
          />
        </div>
        
        <!-- Progress Info -->
        <div class="flex-1 min-w-0 flex items-center">
          <div class="flex items-center space-x-3">
            <span class="text-sm font-semibold text-gray-900">
              {{ toolName }}
            </span>
            <div class="flex items-center space-x-2">
              <!-- Status Badge -->
              <span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium"
                    :class="statusBadgeConfig.classes">
                {{ progressSummary }}
                <span v-if="statusBadgeConfig.isAnimated" class="animated-ellipsis"></span>
              </span>
            </div>
          </div>
        </div>
      </div>
      
      <!-- Expand/collapse arrow with rotation animation -->
      <component 
        :is="progress.is_expanded ? ChevronDownIcon : ChevronRightIcon" 
        class="h-5 w-5 text-gray-400 transition-transform duration-200 group-hover:text-gray-600" 
      />
    </button>

    <!-- Enhanced Progress Details (Expandable) -->
    <div v-if="progress.is_expanded" class="border-t border-gray-100 bg-gradient-to-br from-gray-50 to-white">
      <!-- Current Phase (if active) -->
      <div v-if="currentPhase" class="p-4 bg-gray-50 border-b border-gray-200">
        <div class="flex items-center space-x-3">
          <component :is="PlayIcon" class="h-4 w-4 text-blue-600 animate-pulse" />
          <span class="text-xs font-semibold text-gray-700 uppercase tracking-wide">
            Currently Running
          </span>
        </div>
        <div class="mt-2">
          <span class="text-sm font-medium text-gray-900">{{ currentPhase.phase_name }}</span>
        </div>
        <div v-if="currentPhase.message" class="mt-2 text-sm text-gray-700 bg-white/50 rounded-lg p-2">
          {{ currentPhase.message }}
        </div>
      </div>
      
      <!-- Enhanced Phase Timeline -->
      <div class="p-4 space-y-4">
        <div v-if="totalPhases === 0" class="text-center py-8 text-gray-500 text-sm">
          <ClockIcon class="h-8 w-8 mx-auto mb-2 text-gray-300" />
          <div class="italic">No progress information available</div>
        </div>
        
        <template v-for="(phase, index) in progress.phases" :key="phase.phase">
          <div class="relative">
            <!-- Phase Card -->
            <div class="group transition-all duration-200">
              <div class="flex items-start space-x-4 p-3 rounded-lg border transition-all duration-200"
                   :class="getPhaseStatusColor(phase)">
                
                                <!-- Phase Icon -->
                <div class="flex-shrink-0">
                  <component 
                    :is="getPhaseIcon(phase)" 
                    class="h-5 w-5 transition-all duration-200" 
                    :class="getPhaseIconColor(phase.visual)"
                  />
                </div>
                
                <!-- Phase Content -->
                <div class="flex-1 min-w-0">
                  <div class="flex items-center justify-between mb-1">
                    <span class="text-sm font-semibold text-gray-900 flex items-center space-x-2">
                      <span>{{ getPhaseEmoji(phase.phase_name) }} {{ phase.phase_name }}</span>

                    </span>
                    <div v-if="phase.duration_ms" class="text-xs text-gray-500 font-medium bg-white/70 px-2 py-1 rounded-full">
                      {{ formatDuration(phase.duration_ms) }}
                    </div>
                  </div>
                  
                  <!-- Phase Message -->
                  <div v-if="phase.message" class="text-sm text-gray-700 mb-2 leading-relaxed">
                    {{ phase.message }}
                    
                    <!-- Website Links (if any) -->
                    <div v-if="extractWebsiteLinks(phase.message).length > 0" class="mt-2 flex flex-wrap gap-2">
                      <a v-for="link in extractWebsiteLinks(phase.message)" 
                         :key="link.url"
                         :href="link.url" 
                         target="_blank"
                         class="inline-flex items-center space-x-1 text-xs bg-blue-100 hover:bg-blue-200 text-gray-700 px-2 py-1 rounded-full transition-colors duration-200 group">
                        <LinkIcon class="h-3 w-3" />
                        <span>{{ link.domain }}</span>
                        <span class="opacity-0 group-hover:opacity-100 transition-opacity">↗</span>
                      </a>
                    </div>
                  </div>
                  
                  <!-- Enhanced Phase Metadata -->
                  <div v-if="Object.keys(phase.metadata).length > 0" class="space-y-1">
                    <div v-for="item in formatMetadata(phase.metadata)" 
                         :key="item"
                         class="inline-block text-xs bg-white/70 text-gray-600 px-2 py-1 rounded-full mr-2 mb-1">
                      {{ item }}
                    </div>
                  </div>
                </div>
              </div>
            </div>
            
            <!-- Connector line (except for last item) -->
            <div v-if="index < progress.phases.length - 1" 
                 class="absolute left-6 top-full w-0.5 h-4 bg-gradient-to-b from-gray-300 to-transparent">
            </div>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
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

/* Smooth transitions for all interactive elements */
* {
  transition-property: transform, shadow, background-color, border-color, opacity;
  transition-timing-function: cubic-bezier(0.4, 0, 0.2, 1);
}

/* Enhanced hover effects */
.group:hover .group-hover\:opacity-100 {
  opacity: 1;
}

.group:hover .group-hover\:text-gray-600 {
  color: rgb(75 85 99);
}
</style> 