/**
 * GenericComponentRegistry.vue
 * 
 * The central component factory for dynamic, backend-driven component rendering.
 * This is the heart of our backend-driven rendering system.
 * 
 * Core Responsibilities:
 * - Route timeline events to appropriate display components
 * - Handle legacy capability types gracefully
 * - Provide fallback rendering for unknown content types
 * - Support lazy loading for performance optimization
 * 
 * Architecture:
 * 1. Receives UnifiedTimelineEvent from UnifiedTimeline
 * 2. Extracts content type from event metadata or data
 * 3. Maps content type to appropriate Vue component
 * 4. Renders component with event data as props
 * 5. Falls back to StructuredContentComponent for unknown types
 * 
 * Backend Integration:
 * - Backend sends DisplayConfig with component_type
 * - Registry maps component_type to Vue component
 * - Component receives full event data for rendering
 * 
 * Adding New Components:
 * 1. Create new component in appropriate directory
 * 2. Add lazy import: const NewComponent = defineAsyncComponent(() => import('./NewComponent.vue'))
 * 3. Add case to getComponentForType() switch statement
 * 4. Update isSupportedContentType() array
 * 
 * Performance:
 * - Uses defineAsyncComponent for code splitting
 * - Components load only when needed
 * - Minimal bundle impact for unused components
 * 
 * @example
 * // Backend sends:
 * {
 *   stage: "progress",
 *   execution: { type: "sub_tool", name: "progress_tracker" },
 *   display_config: { component_type: "progress" },
 *   content: { message: "Processing files...", metadata: {...} }
 * }
 * 
 * // Registry routes to:
 * <StructuredContentComponent :event="event" />
 */

<script setup lang="ts">
import { computed, defineAsyncComponent } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

// --- Component Imports ---
// Core display components
const StructuredContentComponent = defineAsyncComponent(() => import('./StructuredContentComponent.vue'));
const KnowledgeDisplay = defineAsyncComponent(() => import('../shared/content/KnowledgeDisplay.vue'));
const RichAssetDisplay = defineAsyncComponent(() => import('../shared/content/RichAssetDisplay.vue'));
const KnowledgeResultsContent = defineAsyncComponent(() => import('./KnowledgeResultsContent.vue'));

// --- Component Selection Logic ---
const selectedComponent = computed(() => {
  // FIXED: Use correct field paths from backend MessageChunk
  const displayConfig = props.event?.display_config;  // Fix: was props.event?.display
  const contentType = displayConfig?.type || 
                     props.event?.stage ||             // Fix: stage is string, not object
                     'default';

  console.log('GenericComponentRegistry - Display Config:', displayConfig);
  console.log('GenericComponentRegistry - Content Type:', contentType);
  console.log('GenericComponentRegistry - Event Stage:', props.event?.stage);
  console.log('GenericComponentRegistry - Assets:', displayConfig?.assets?.length || 0);
  console.log('GenericComponentRegistry - Display Config Keys:', displayConfig ? Object.keys(displayConfig) : 'none');

  switch (contentType) {
    case 'knowledge_results':
      return KnowledgeResultsContent;
    case 'web_search_results':
      return RichAssetDisplay;
    case 'json':
    case 'structured':
    case 'result':
    case 'default':
    default:
      return StructuredContentComponent;
  }
});

// --- Props to pass to selected component ---
const componentProps = computed(() => {
  const displayConfig = props.event?.display_config;
  const contentType = displayConfig?.type;
  
  // For web_search_results, pass assets to RichAssetDisplay
  if (contentType === 'web_search_results') {
    const assetConfig = displayConfig as any; // Type assertion for assets property
    const assets = assetConfig?.assets || [];
    console.log('GenericComponentRegistry - Passing assets to RichAssetDisplay:', assets.length, assets);
    return {
      assets: assets,
      showHeaders: true
    };
  }
  
  // For knowledge_results and all other components, pass the full event
  return {
    event: props.event
  };
});

</script>

<template>
  <div class="generic-component-registry">
    <!-- Dynamic Component Rendering -->
    <component
      :is="selectedComponent"
      :key="event.call_id + '-' + event.stage + '-' + event.timestamp"
      v-bind="componentProps"
    />
    

  </div>
</template>

<style scoped>
.generic-component-registry {
  /* Minimal styling - let child components handle their own styling */
  @apply w-full;
}
</style> 