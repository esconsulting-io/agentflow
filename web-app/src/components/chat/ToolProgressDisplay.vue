<script setup lang="ts">
/**
 * ToolProgressDisplay.vue
 * 
 * A sophisticated progress display component for tool execution with enhanced animations.
 * 
 * Features:
 * - Real-time progress tracking with visual progress bars
 * - Phase-based timeline with staggered animations
 * - Status indicators with semantic colors and animations
 * - Expandable details with smooth transitions
 * - Professional animation system with hardware acceleration
 * - Accessibility support with reduced motion preferences
 * 
 * Animation System:
 * - animate-pulse-gentle: Subtle pulsing for active elements (2.5s cycle)
 * - animate-ping: Glow effects for status indicators
 * - animate-slide-down: Smooth expansion animation (0.3s)
 * - animate-slide-in-staggered: Sequential phase entrance with 100ms delays
 * - progress-bar-gradient: Shimmer effect on progress bars
 * 
 * Props:
 * @param progress - ToolProgressState with phases and current status
 * @param toolName - Display name of the tool being executed
 * 
 * Emits:
 * @event toggleExpansion - Fired when user toggles expanded view
 * 
 * @example
 * <ToolProgressDisplay 
 *   :progress="toolProgress" 
 *   :toolName="'Web Search'"
 *   @toggleExpansion="handleToggle" 
 * />
 */
import { ref, computed } from 'vue';
import type { ToolProgressState, ToolPhase, VisualTreatment } from '@/types/api/progress-types';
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
  LinkIcon,
  CogIcon
} from '@heroicons/vue/24/outline';

interface Props {
  progress: ToolProgressState;
  toolName?: string;
}

const props = withDefaults(defineProps<Props>(), {
  toolName: 'Tool'
});

const isExpanded = ref(false);

// Calculate overall progress percentage
const progressPercentage = computed(() => {
  if (!props.progress.phases || props.progress.phases.length === 0) return 0;
  
  const completedPhases = props.progress.phases.filter(p => p.status === 'completed').length;
  return Math.round((completedPhases / props.progress.phases.length) * 100);
});

// Get the current running or last phase
const getCurrentPhase = () => {
  if (!props.progress.phases || props.progress.phases.length === 0) return null;
  
  const runningPhase = props.progress.phases.find(p => p.status === 'running');
  if (runningPhase) return runningPhase.phase_name;
  
  const lastPhase = props.progress.phases[props.progress.phases.length - 1];
  return lastPhase.phase_name;
};

// Get appropriate icon based on progress state
const getProgressIcon = () => {
  if (progressPercentage.value === 100) return CheckCircleIcon;
  if (progressPercentage.value > 0) return CogIcon;
  return ClockIcon;
};

const formatDuration = (duration: number): string => {
  if (duration < 1000) return `${duration}ms`;
  if (duration < 60000) return `${(duration / 1000).toFixed(1)}s`;
  return `${(duration / 60000).toFixed(1)}m`;
};

const getPhaseStatusClasses = (status: string) => {
  switch (status) {
    case 'running':
      return 'bg-blue-100 text-blue-700';
    case 'completed':
      return 'bg-green-100 text-green-700';
    case 'failed':
      return 'bg-red-100 text-red-700';
    default:
      return 'bg-gray-100 text-gray-700';
  }
};

// Add unified status badge configuration
const { getStatusBadge } = useUniversalDisplay();
const statusBadgeConfig = computed(() => getStatusBadge(overallStatus.value, 'tool'));

const overallStatus = computed(() => {
  if (props.progress.phases.some(p => p.status === 'failed')) return 'failed';
  if (props.progress.phases.some(p => p.status === 'running')) return 'running';
  if (props.progress.phases.every(p => p.status === 'completed')) return 'completed';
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
    case 'active': return 'text-blue-600 animate-pulse-gentle';
    case 'info': return 'text-blue-600';
    case 'warning': return 'text-amber-600';
    case 'neutral': return 'text-gray-400';
    default: return 'text-gray-400';
  }
};

const getPhaseEmoji = () => {
  // No emojis - clean professional display
  return '';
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

  // Add phase animation delays for staggered entrance
  const getPhaseAnimationDelay = (index: number) => {
    return `${index * 100}ms`;
  };
</script>

<template>
  <div class="bg-white rounded-xl border border-gray-200 overflow-hidden">
    <!-- Enhanced Progress header with gradient -->
    <div class="bg-gradient-to-r from-blue-50 to-indigo-50 px-4 py-2 border-b border-blue-200">
      <div class="flex items-center space-x-2">
        <component :is="getProgressIcon()" class="w-4 h-4 text-blue-500 flex-shrink-0" />
        <span class="text-xs font-semibold text-blue-700 uppercase tracking-wide">Progress</span>
        <span class="text-xs text-blue-600 font-medium">
          {{ progressPercentage }}%
        </span>
      </div>
    </div>

    <!-- Progress content -->
    <div class="p-4">
      <!-- Progress bar -->
      <div class="mb-3">
        <div class="flex justify-between text-xs text-gray-600 mb-1">
          <span>{{ getCurrentPhase() || 'Starting...' }}</span>
          <span>{{ progressPercentage }}%</span>
        </div>
        <div class="w-full bg-gray-200 rounded-full h-2">
          <div 
            class="bg-blue-500 h-2 rounded-full transition-all duration-300 ease-out"
            :style="{ width: `${Math.max(0, Math.min(100, progressPercentage))}%` }"
          ></div>
        </div>
      </div>

      <!-- Current phase info -->
      <div v-if="getCurrentPhase()" class="text-sm text-gray-700 mb-2">
        <strong>Current:</strong> {{ getCurrentPhase() }}
      </div>



      <!-- Phase details (expandable) -->
      <div v-if="progress.phases && progress.phases.length > 0">
        <button 
          @click="isExpanded = !isExpanded"
          class="flex items-center space-x-2 text-xs text-blue-600 hover:text-blue-700 transition-colors"
        >
          <component 
            :is="isExpanded ? ChevronDownIcon : ChevronRightIcon" 
            class="w-3 h-3"
          />
          <span>{{ isExpanded ? 'Hide' : 'Show' }} details ({{ progress.phases.length }} phases)</span>
        </button>

        <div v-if="isExpanded" class="mt-3 space-y-2">
          <div 
            v-for="(phase, index) in progress.phases" 
            :key="phase.phase"
            class="bg-gray-50 border border-gray-200 rounded-lg p-3 text-xs"
          >
            <div class="flex items-center justify-between mb-1">
              <span class="font-medium text-gray-800">{{ phase.phase_name }}</span>
              <span 
                class="px-2 py-0.5 rounded-full text-xs font-medium"
                :class="getPhaseStatusClasses(phase.status)"
              >
                {{ phase.status }}
              </span>
            </div>
            <div v-if="phase.message" class="text-gray-600 mb-2">
              {{ phase.message }}
            </div>
            <div v-if="phase.metadata?.progress_percent !== undefined" class="mb-2">
              <div class="w-full bg-gray-200 rounded-full h-1">
                <div 
                  class="bg-blue-400 h-1 rounded-full transition-all duration-200"
                  :style="{ width: `${Math.max(0, Math.min(100, phase.metadata.progress_percent))}%` }"
                ></div>
              </div>
            </div>
            <div v-if="phase.duration_ms" class="text-gray-500 text-xs">
              <strong>Duration:</strong> {{ formatDuration(phase.duration_ms) }}
            </div>
          </div>
        </div>
      </div>


    </div>
  </div>
</template>

<style scoped>
/* Enhanced pulse animation - more gentle and professional */
.animate-pulse-gentle {
  animation: pulse-gentle 2.5s cubic-bezier(0.4, 0, 0.6, 1) infinite;
}

@keyframes pulse-gentle {
  0%, 100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.7;
    transform: scale(1.05);
  }
}

/* Ping animation for glow effects */
.animate-ping {
  animation: ping 2s cubic-bezier(0, 0, 0.2, 1) infinite;
}

@keyframes ping {
  75%, 100% {
    transform: scale(2);
    opacity: 0;
  }
}

/* Slide down animation for expandable content */
.animate-slide-down {
  animation: slide-down 0.3s ease-out;
}

@keyframes slide-down {
  from {
    opacity: 0;
    transform: translateY(-10px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

/* Fade in animation */
.animate-fade-in {
  animation: fade-in 0.4s ease-out;
}

@keyframes fade-in {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}

/* Staggered slide-in animation for phase items */
.animate-slide-in-staggered {
  animation: slide-in-staggered 0.4s ease-out both;
}

@keyframes slide-in-staggered {
  from {
    opacity: 0;
    transform: translateX(-20px) scale(0.95);
  }
  to {
    opacity: 1;
    transform: translateX(0) scale(1);
  }
}

/* Enhanced ellipsis animation */
.animated-ellipsis::after {
  content: "";
  animation: ellipsis 1.8s ease-in-out infinite;
}

@keyframes ellipsis {
  0% { content: ""; }
  20% { content: "."; }
  40% { content: ".."; }
  60% { content: "..."; }
  80% { content: "..."; }
  100% { content: ""; }
}

/* Progress bar animation */
.progress-bar {
  position: relative;
  overflow: hidden;
}

.progress-bar::before {
  content: '';
  position: absolute;
  top: 0;
  left: -100%;
  width: 100%;
  height: 100%;
  background: linear-gradient(90deg, transparent, rgba(255,255,255,0.4), transparent);
  animation: shimmer 2s infinite;
}

@keyframes shimmer {
  0% {
    left: -100%;
  }
  100% {
    left: 100%;
  }
}

/* Enhanced hover effects with smooth transitions */
.group:hover .group-hover\:scale-110 {
  transform: scale(1.1);
}

.group:hover .group-hover\:text-gray-600 {
  color: rgb(75 85 99);
}

.group/link:hover .group-hover\/link\:opacity-100 {
  opacity: 1;
}

.group/link:hover .group-hover\/link\:translate-x-0\.5 {
  transform: translateX(0.125rem);
}

/* Backdrop blur support */
.backdrop-blur-sm {
  backdrop-filter: blur(4px);
}

/* Enhanced transitions for all interactive elements */
* {
  transition-property: transform, box-shadow, background-color, border-color, opacity, color;
  transition-timing-function: cubic-bezier(0.4, 0, 0.2, 1);
}

/* Smooth scale animations */
.hover\:scale-\[1\.02\]:hover {
  transform: scale(1.02);
}

/* Enhanced shadow transitions */
.hover\:shadow-md:hover {
  box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06);
}

/* Rotation animation for chevron */
.rotate-90 {
  transform: rotate(90deg);
}

/* Status indicator pulse for running phases */
.animate-pulse-gentle .w-2 {
  animation: status-pulse 1.5s ease-in-out infinite;
}

@keyframes status-pulse {
  0%, 100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.6;
    transform: scale(1.2);
  }
}

/* Gradient progress bar with shimmer effect */
.progress-bar-gradient {
  background: linear-gradient(90deg, #3b82f6, #10b981);
  position: relative;
  overflow: hidden;
}

.progress-bar-gradient::after {
  content: '';
  position: absolute;
  top: 0;
  left: -100%;
  width: 100%;
  height: 100%;
  background: linear-gradient(90deg, transparent, rgba(255,255,255,0.3), transparent);
  animation: progress-shimmer 2s infinite;
}

@keyframes progress-shimmer {
  0% {
    left: -100%;
  }
  100% {
    left: 100%;
  }
}

/* Enhanced focus states for accessibility */
button:focus-visible {
  outline: 2px solid #3b82f6;
  outline-offset: 2px;
}

a:focus-visible {
  outline: 2px solid #3b82f6;
  outline-offset: 2px;
}

/* Enhanced hover effects and animations matching ToolDisplay */
.transition-all {
  transition: all 0.15s ease;
}

.bg-blue-500 {
  animation: progress-pulse 2s ease-in-out infinite;
}

@keyframes progress-pulse {
  0%, 100% { 
    background-color: #3b82f6;
  }
  50% { 
    background-color: #60a5fa;
  }
}

/* Animated ellipsis for status badges */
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
</style> 