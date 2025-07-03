/**
 * Unified Event System Types - Simplified Container Architecture
 * 
 * Matches the flattened backend MessageChunk structure exactly.
 * Uses simple container logic: START = Container, Everything else = Content.
 * Visibility is handled separately after container building.
 */

// web-app/src/types/unifiedEvents.ts
import type { Component } from 'vue'
import { reactive } from 'vue'
import { ChunkStage, ChunkState, ChunkStatus, ExecutionType } from './enums'

export interface StageProcessor {
  type: string
  startChunks: string[]
  contentChunks: string[]
  resultChunks: string[]
  endChunks: string[]
  displayComponent: Component
  icon: Component
  displayName: {
    streaming: string
    completed: string
  }
  parseContent: (content: string) => any
}

/**
 * Timeline Event - Exactly matches backend MessageChunk structure
 * 
 * CRITICAL: This must stay in sync with agent-server/framework/models/stream_models.py
 */
export interface UnifiedTimelineEvent {
  // === CONVERSATION CONTEXT ===
  conversation_id: string
  message_id: string
  
  // === CALL HIERARCHY (Container Logic) ===
  call_id: string                    // Container ID
  parent_call_id?: string           // Parent container for nesting
  root_call_id: string
  
  // === EXECUTION METADATA (Flattened) ===
  call_type: ExecutionType          // agent, sub_agent, tool
  call_name: string                 // "MasterAgent", "run_soql_query"
  
  // === THREE-FIELD STATUS SYSTEM ===
  stage: ChunkStage                 // start, input, progress, result, end
  state: ChunkState                 // active, complete, error
  status?: ChunkStatus              // success, error, warning (optional)
  
  // === CONTENT & DISPLAY ===
  content?: any
  display_config?: {
    type: string                    // Component type (matches backend)
    title?: string
    description?: string
    icon?: string
    accent_color?: string
    expandable?: boolean
    start_expanded?: boolean
    show_header?: boolean
    show_in_timeline?: boolean
    duration?: number               // Legacy field - use duration_ms instead
    duration_ms?: number            // Precise duration in milliseconds from backend
    assets?: Array<Record<string, any>>  // Assets for RichAssetDisplay
    metadata?: Record<string, any>
  }
  
  // === ORDERING ===
  timestamp: string                 // ISO string from backend datetime
  sequence_id?: number
}

/**
 * Container for organizing timeline events
 * Simple structure for the universal container logic
 */
export interface TimelineContainer {
  id: string                        // call_id
  parentId?: string                 // parent_call_id
  chunks: UnifiedTimelineEvent[]    // All chunks for this container
  children: TimelineContainer[]     // Nested containers
  
  // Display properties (from first START chunk)
  title?: string
  icon?: string
  visible: boolean                  // Will be set by visibility rules
  expandable: boolean
  expanded: boolean
  
  // State tracking
  isComplete: boolean
  hasError: boolean
}

/**
 * Message structure used by streaming processor
 * Compatible with existing Message interface
 */
export interface UnifiedMessage {
  id: string
  role: 'user' | 'assistant' | 'system' | 'error'
  content: string
  events: UnifiedTimelineEvent[]
  timestamp: number
  isStreaming: boolean
}

// === UTILITY FUNCTIONS (Essential Only) ===

/**
 * Sort events reliably with fallback handling
 * Hardened: No assumptions about data quality
 */
export function sortEventsSafely(events: UnifiedTimelineEvent[]): UnifiedTimelineEvent[] {
  return [...events].sort(compareEvents)
}

// Comparator extracted for reuse
export function compareEvents(a: UnifiedTimelineEvent, b: UnifiedTimelineEvent): number {
  const aHasSeq = typeof a.sequence_id === 'number'
  const bHasSeq = typeof b.sequence_id === 'number'

  if (aHasSeq && bHasSeq) return (a.sequence_id as number) - (b.sequence_id as number)
  if (aHasSeq) return -1
  if (bHasSeq) return 1

  try {
    const timeA = new Date(a.timestamp).getTime()
    const timeB = new Date(b.timestamp).getTime()
    if (isNaN(timeA) || isNaN(timeB)) return 0
    return timeA - timeB
  } catch { return 0 }
}

/**
 * Check if event is a container start
 * Simple rule: START stage creates containers
 */
export function isContainerStart(event: UnifiedTimelineEvent): boolean {
  return event.stage === ChunkStage.START
}

/**
 * Get container title safely
 * Hardened: Multiple fallback options
 */
export function getContainerTitle(event: UnifiedTimelineEvent): string {
  return event.display_config?.title || 
         event.call_name || 
         `${event.call_type} ${event.call_id.slice(-4)}`
}

/**
 * Get container icon safely
 * Hardened: Default icons for each type
 */
export function getContainerIcon(event: UnifiedTimelineEvent): string {
  if (event.display_config?.icon) {
    return event.display_config.icon
  }
  
  // Default icons by execution type
  switch (event.call_type) {
    case ExecutionType.AGENT: return 'user-circle'
    case ExecutionType.SUB_AGENT: return 'robot'
    case ExecutionType.TOOL: return 'wrench'
    default: return 'circle'
  }
}

/**
 * Build container hierarchy from ALL events
 * Final response chunks are now excluded at the source
 */
export function buildContainerHierarchy(events: UnifiedTimelineEvent[]): TimelineContainer[] {
  const containers = new Map<string, TimelineContainer>();
  const allEvents = sortEventsSafely(events);

  // First pass: Create all containers from START events, ensuring no duplicates.
  for (const event of allEvents) {
    if (isContainerStart(event)) {
      if (!containers.has(event.call_id)) {
        const container: TimelineContainer = reactive({
          id: event.call_id,
          parentId: event.parent_call_id,
          chunks: [], // Chunks will be added in the third pass
          children: [],
          title: getContainerTitle(event),
          icon: getContainerIcon(event),
          visible: true,
          expandable: event.display_config?.expandable || false,
          expanded: event.display_config?.start_expanded || false,
          isComplete: false,
          hasError: false
        });
        containers.set(event.call_id, container);
      }
    }
  }

  // Second pass: Link children to parents and identify the true root containers.
  const rootContainers: TimelineContainer[] = [];
  for (const container of containers.values()) {
    if (container.parentId && containers.has(container.parentId)) {
      // This is a child, add it to its parent.
      containers.get(container.parentId)!.children.push(container);
    } else {
      // This is a true root container.
      rootContainers.push(container);
    }
  }

  // Third pass: Populate all containers with their corresponding chunks.
  for (const event of allEvents) {
    if (containers.has(event.call_id)) {
      const container = containers.get(event.call_id)!;
      container.chunks.push(event);

      // Update container state as chunks are added.
      if (event.stage === ChunkStage.END) {
        container.isComplete = true;
      }
      if (event.status === ChunkStatus.ERROR) {
        container.hasError = true;
      }

      // Ensure chunks remain sorted inside container
      container.chunks.sort(compareEvents);
    }
  }
  
  // Helper to get the earliest meaningful event (prefer START)
  const getStartEvent = (c: TimelineContainer): UnifiedTimelineEvent | undefined => {
    const start = c.chunks.find(ch => ch.stage === ChunkStage.START)
    return start ?? c.chunks[0]
  }

  const sortedRoots = rootContainers.sort((a, b) => {
    const evA = getStartEvent(a)
    const evB = getStartEvent(b)
    if (!evA || !evB) return 0
    return compareEvents(evA, evB)
  });

  // Combine roots, promoting master children if master exists
  const masterIndex = sortedRoots.findIndex(r => r.title === 'MasterAgent')
  if (masterIndex !== -1) {
    const master = sortedRoots[masterIndex]
    const combined = [...master.children, ...sortedRoots.filter((_, idx) => idx !== masterIndex)]
    return combined.sort((a, b) => {
      const evA = getStartEvent(a)
      const evB = getStartEvent(b)
      if (!evA || !evB) return 0
      return compareEvents(evA, evB)
    })
  }

  return sortedRoots;
}

export function createUnifiedEvent(
  options: UnifiedTimelineEvent
): UnifiedTimelineEvent {
  return {
    ...options
  }
}

export function findStreamingEvent(
  events: UnifiedTimelineEvent[],
  callId: string
): UnifiedTimelineEvent | undefined {
  // Find streaming event by call_id instead of stream_id
  return events.find(e => e.call_id === callId && e.stage !== ChunkStage.END)
}

export function groupEventsByCall(
  events: UnifiedTimelineEvent[]
): Map<string, UnifiedTimelineEvent[]> {
  const grouped = new Map<string, UnifiedTimelineEvent[]>()
  
  for (const event of events) {
    const callId = event.call_id
    if (!grouped.has(callId)) {
      grouped.set(callId, [])
    }
    grouped.get(callId)!.push(event)
  }
  
  // Sort events within each call by sequence_id, fallback to timestamp
  for (const [, callEvents] of grouped) {
    callEvents.sort((a, b) => {
      // Primary sort: sequence_id (if available)
      if (a.sequence_id !== undefined && b.sequence_id !== undefined) {
        return a.sequence_id - b.sequence_id
      }
      // Fallback sort: timestamp
      return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    })
  }
  
  return grouped
}

export function buildEventHierarchy(
  events: UnifiedTimelineEvent[]
): UnifiedTimelineEvent[] {
  const eventMap = new Map<string, UnifiedTimelineEvent>()
  const rootEvents: UnifiedTimelineEvent[] = []
  
  // Create lookup map
  for (const event of events) {
    eventMap.set(event.call_id, event)  // Use call_id, not execution.call_id
  }
  
  // Build hierarchy
  for (const event of events) {
    if (!event.parent_call_id) {
      // Root level event
      rootEvents.push(event)
    } else {
      // Child event - would be handled by parent in nested rendering
      // For now, we'll include all events at root level
      // The actual nesting will be handled by components
      rootEvents.push(event)
    }
  }
  
  return rootEvents.sort((a, b) => {
    // Primary sort: sequence_id (if available)
    if (a.sequence_id !== undefined && b.sequence_id !== undefined) {
      return a.sequence_id - b.sequence_id
    }
    // Fallback sort: timestamp
    return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
  })
}

export function sortEventsByTimestamp(
  events: UnifiedTimelineEvent[]
): UnifiedTimelineEvent[] {
  return [...events].sort((a, b) => {
    // Primary sort: sequence_id (if available)
    if (a.sequence_id !== undefined && b.sequence_id !== undefined) {
      return a.sequence_id - b.sequence_id
    }
    // Fallback sort: timestamp
    return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
  })
}