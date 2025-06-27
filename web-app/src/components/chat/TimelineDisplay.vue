<script setup lang="ts">
import { computed, ref, shallowRef, watchEffect } from 'vue';
import { useIconSystem } from '@/composables/useIconSystem';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { ChunkStage } from '@/types/enums';
import { ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/outline';
import { processTimelineEvents } from '@/utils/timelineProcessor';
import TimelineContainer from '@/components/shared/timeline/TimelineContainer.vue';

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
const toggleExpansion = () => { isExpanded.value = !isExpanded.value; };

// --- Timeline Processing ---
const processedTimeline = shallowRef(processTimelineEvents(props.events));
watchEffect(() => { processedTimeline.value = processTimelineEvents(props.events); });

// Helper to get active operations
const getActiveOperations = (): Array<{ call_name: string; icon?: string }> => {
  const started = new Map<string, { call_name: string; icon?: string }>();
  const ended = new Set<string>();
  props.events.filter(e => e.stage === ChunkStage.START).forEach(e => started.set(e.call_id, { call_name: e.call_name, icon: e.display_config?.icon }));
  props.events.filter(e => e.stage === ChunkStage.END).forEach(e => ended.add(e.call_id));
  return Array.from(started.entries()).filter(([id]) => !ended.has(id)).map(([_, v]) => v);
};

const getLatestProgress = () => {
  const progressChunks = props.events
    .filter(e => e.stage === ChunkStage.PROGRESS)
    .sort((a,b)=> new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime());
  if (!progressChunks.length) return null;
  const activeIds = new Set(getActiveOperations().map(op => op.call_name));
  const latest = progressChunks.find(p => activeIds.has(p.call_name));
  return latest || null;
};

// Status info
const statusInfo = computed(() => {
  if (props.isInitialLoading || (!props.events.length && !props.isMessageComplete)) return { text:'Thinking', shouldAnimate:true, icon:null };
  const active = getActiveOperations();
  const latestProgress = getLatestProgress();
  if (latestProgress) return { text: latestProgress.call_name, shouldAnimate:true, icon: latestProgress.display_config?.icon };
  if (active.length) return { text: active[active.length-1].call_name, shouldAnimate:true, icon: active[active.length-1].icon };
  const endChunks = props.events.filter(e=>e.stage===ChunkStage.END);
  const latest = endChunks[endChunks.length-1];
  return { text:'Thought for a few seconds', shouldAnimate:false, icon: latest?.display_config?.icon || 'check_circle' };
});

const displayText = computed(()=>statusInfo.value.text.replace(/\.\.\.$/,''));
const iconComponent = computed(()=> statusInfo.value.icon ? resolveIcon(statusInfo.value.icon,'status').component : null);
const shouldShow = computed(()=> (statusInfo.value.text && statusInfo.value.text!=='') || props.events.length>0);
const hasExpandableContent = computed(()=> props.events.length>0);
</script>

<template>
  <div v-if="shouldShow" class="timeline-display">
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
          class="status-icon w-4 h-4 flex-shrink-0 overflow-hidden" 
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
    
    <!-- Expandable Timeline Content (from UnifiedTimeline) -->
    <div 
      v-if="hasExpandableContent && isExpanded" 
      class="timeline-content"
    >
      <div class="unified-timeline">
        <!-- ChatGPT-style timeline with connecting lines -->
        <div 
          v-for="(container, index) in processedTimeline.containers" 
          :key="container.id"
          class="timeline-item-wrapper"
          :class="{
            'is-first': index === 0,
            'is-last': index === processedTimeline.containers.length - 1
          }"
        >
          <!-- Vertical connector handled via CSS pseudo-element -->
          <!-- Timeline container -->
          <TimelineContainer
            :container="container"
            :data-timeline-index="index"
            :data-timeline-total="processedTimeline.containers.length"
          />
        </div>
      </div>
    </div>
  </div>
</template> 