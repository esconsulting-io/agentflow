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
 *   display_config: { component_type: "progress" },
 *   content: { phase: "processing", message: "Working..." }
 * }
 * 
 * // Registry routes to:
 * <ToolProgressDisplay :event="event" />
 */

<script setup lang="ts">
import { computed, defineAsyncComponent } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { ChunkStage } from '@/types/enums';

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

// --- Component Imports ---
// Core display components
const StructuredContentComponent = defineAsyncComponent(() => import('./StructuredContentComponent.vue'));
const KnowledgeDisplay = defineAsyncComponent(() => import('../shared/content/KnowledgeDisplay.vue'));
const ToolProgressDisplay = defineAsyncComponent(() => import('../chat/displays/ToolProgressDisplay.vue'));

// --- Component Selection Logic ---
const selectedComponent = computed(() => {
  // FIXED: Use correct field paths from backend MessageChunk
  const displayConfig = props.event?.display_config;  // Fix: was props.event?.display
  const contentType = displayConfig?.component_type || 
                     props.event?.stage ||             // Fix: stage is string, not object
                     'default';

  console.log(`[ComponentRegistry] Resolving component for type: ${contentType} (stream: ${props.event?.stream_id})`);
  
  // Handle progress chunks specifically
  if (props.event?.stage === ChunkStage.PROGRESS) {
    console.log(`[ComponentRegistry] Progress chunk detected - using ToolProgressDisplay`);
    return ToolProgressDisplay;
  }
  
  switch (contentType) {
    // Progress display
    case 'progress':
      return ToolProgressDisplay;
    
    // Knowledge content
    case 'knowledge':
    case 'knowledge_result':
      return KnowledgeDisplay;
    
    // Tool responses
    case 'search_tool':
    case 'knowledge_search':
    case 'web_search':
      return KnowledgeDisplay;
    
    // Legacy capability types - now handled by unified tool progress
    case 'planning':
    case 'reasoning': 
    case 'reflection':
      console.log(`[ComponentRegistry] Legacy capability type '${contentType}' - using StructuredContentComponent`);
      return StructuredContentComponent;
    
    // Agent-specific legacy types - now handled by unified tool progress  
    case 'agent_planning':
    case 'agent_reasoning':
    case 'agent_reflection':
      console.log(`[ComponentRegistry] Legacy agent capability type '${contentType}' - using StructuredContentComponent`);
      return StructuredContentComponent;
    
    // Default structured content
    default:
      console.log(`[ComponentRegistry] Using StructuredContentComponent for type: ${contentType}`);
      return StructuredContentComponent;
  }
});


</script>

<template>
  <div class="generic-component-registry">
    <!-- Dynamic Component Rendering -->
    <component
      :is="selectedComponent"
      :event="event"
      :key="event.stream_id + '-' + event.stage + '-' + event.call_id"
    />
    

  </div>
</template>

<style scoped>
.generic-component-registry {
  /* Minimal styling - let child components handle their own styling */
  @apply w-full;
}
</style> 