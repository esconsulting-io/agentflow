/**
 * Timeline Processor - Hierarchical Visibility System
 * 
 * Processes ALL backend chunks, then applies visibility rules:
 * 1. START chunk determines container visibility (gatekeeper)
 * 2. Individual chunks can be hidden within visible containers
 * 3. Hidden parents block ALL children (hierarchical blocking)
 */

import type { UnifiedTimelineEvent, TimelineContainer } from '@/types/unifiedEvents'
import { buildContainerHierarchy } from '@/types/unifiedEvents'
import { ChunkStage } from '@/types/enums'

/**
 * Simple processed timeline structure
 */
export interface ProcessedTimeline {
  containers: TimelineContainer[]
}

/**
 * Main processing function - Process ALL, Filter by Visibility Rules
 * 
 * 1. Process ALL events (no filtering)
 * 2. Build complete container hierarchy
 * 3. Apply hierarchical visibility rules
 * 4. Extract master agent response (with access to END chunks!)
 */
export function processTimelineEvents(rawEvents: UnifiedTimelineEvent[]): ProcessedTimeline {
  // Step 1: Process ALL events - no filtering at this stage
  const allContainers = buildContainerHierarchy(rawEvents)
  
  // Step 2: Apply hierarchical visibility rules
  const visibleContainers = applyVisibilityRules(allContainers)
  
  return {
    containers: visibleContainers
  }
}

/**
 * Apply hierarchical visibility rules
 * 
 * Rule 1: START chunk determines container visibility (gatekeeper)
 * Rule 2: Individual chunks can be hidden within visible containers  
 * Rule 3: Hidden parents block ALL children (recursive filtering)
 */
function applyVisibilityRules(containers: TimelineContainer[]): TimelineContainer[] {
  return containers
    .filter(container => isContainerVisible(container))
    .map(container => ({
      ...container,
      chunks: container.chunks.filter(chunk => isChunkVisible(chunk)),
      children: applyVisibilityRules(container.children) // Recursive application
    }))
    .filter(container => hasVisibleContent(container)) // Remove empty containers
}

/**
 * Rule 1: Container visibility determined by START chunk
 */
function isContainerVisible(container: TimelineContainer): boolean {
  const startChunk = container.chunks.find(c => c.stage === ChunkStage.START)
  return startChunk?.display_config?.show_in_timeline !== false
}

/**
 * Rule 2: Individual chunk visibility within visible containers
 */
function isChunkVisible(chunk: UnifiedTimelineEvent): boolean {
  return chunk.display_config?.show_in_timeline !== false
}

/**
 * Check if container has any visible content after filtering
 */
function hasVisibleContent(container: TimelineContainer): boolean {
  return container.chunks.length > 0 || container.children.length > 0
}



// Removed unused utility functions for cleaner code 