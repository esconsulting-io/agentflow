/**
 * Timeline Processor - Hierarchical Visibility System
 * 
 * Processes ALL backend chunks, then applies visibility rules:
 * 1. START chunk determines container visibility (gatekeeper)
 * 2. Individual chunks can be hidden within visible containers
 * 3. Hidden parents block ALL children (hierarchical blocking)
 */

import type { UnifiedTimelineEvent, TimelineContainer } from '../types/unifiedEvents'
import { buildContainerHierarchy } from '../types/unifiedEvents'
import { ChunkStage } from '../types/enums'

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
      chunks: container.chunks.filter(chunk => {
        if (chunk.stage === ChunkStage.END) {
          // Always keep END chunks so container state (complete/error) is accurate
          return true
        }
        return isChunkVisible(chunk)
      }),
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

// ──────────────────────────────────────────
// NEW: Flat render-item model (block or nested container)

export type TimelineItem =
  | { kind: 'block'; stage: 'input' | 'progress' | 'result'; chunks: UnifiedTimelineEvent[] }
  | { kind: 'container'; container: TimelineContainer }

/**
 * Build a flat, chronologically sorted list of items (blocks + child containers)
 * for a given container. This allows the view layer to render with a single v-for.
 */
export function buildTimelineItems(container: TimelineContainer): TimelineItem[] {
  // 1. Stage blocks collapsing
  const blocks: TimelineItem[] = []
  for (const ev of container.chunks) {
    if (ev.stage === 'start' || ev.stage === 'end') continue
    let blk = blocks.find((b) => b.kind === 'block' && (b as any).stage === ev.stage) as
      | (TimelineItem & { kind: 'block' })
      | undefined
    if (!blk) {
      blk = { kind: 'block', stage: ev.stage as any, chunks: [] }
      blocks.push(blk)
    }
    blk.chunks.push(ev)
  }

  // 2. Child containers
  const childItems: TimelineItem[] = container.children.map((c: TimelineContainer) => ({
    kind: 'container',
    container: c,
  }))

  const all = [...blocks, ...childItems]

  // Sort by timestamp - PROGRESS uses first chunk, RESULT uses last chunk for proper ordering
  const getTimestamp = (item: TimelineItem): number => {
    if (item.kind === 'block') {
      switch (item.stage) {
        case 'result':
          // Use last chunk timestamp for RESULT blocks so they appear after child containers
          return new Date(item.chunks[item.chunks.length - 1].timestamp).getTime()
        case 'input':
        case 'progress':
        default:
          // Use first chunk timestamp for INPUT/PROGRESS blocks
          return new Date(item.chunks[0].timestamp).getTime()
      }
    }
    const start = item.container.chunks.find((c) => c.stage === ChunkStage.START) || item.container.chunks[0]
    return new Date(start.timestamp).getTime()
  }

  const firstSeq = (item: TimelineItem): number => {
    if (item.kind === 'block') {
      return item.chunks[0].sequence_id ?? 0
    }
    const start = item.container.chunks.find((c) => c.stage === ChunkStage.START) || item.container.chunks[0]
    return start.sequence_id ?? 0
  }

  return all.sort((a, b) => getTimestamp(a) - getTimestamp(b) || firstSeq(a) - firstSeq(b))
} 