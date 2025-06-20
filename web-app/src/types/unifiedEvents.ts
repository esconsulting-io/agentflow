/**
 * Unified Event System Types - Updated for New Event Structure
 * 
 * Updated to match the new backend event structure with:
 * - call_id for timeline grouping
 * - execution hierarchy for infinite nesting
 * - simplified content structure
 * - three-field status system (stage, state, status)
 */

// web-app/src/types/unifiedEvents.ts
// REMOVED: uuidv4 - unused import
import type { Component } from 'vue'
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

export interface UnifiedMessage {
  id: string
  role: 'user' | 'assistant' | 'system' | 'error'
  content: string
  events: UnifiedTimelineEvent[]
  timestamp: number
  isStreaming: boolean
  subAgentTimelines?: any
}

/**
 * Unified Timeline Event - Exactly Matches Backend MessageChunk Structure
 * 
 * This interface exactly matches the MessageChunk from the backend
 * for seamless frontend-backend integration using the three-field status system.
 */
export interface UnifiedTimelineEvent {
  // Required core fields
  conversation_id: string
  message_id: string
  call_id: string
  parent_call_id?: string
  root_call_id: string
  
  // Execution context - matches ExecutionRef from backend
  execution: {
    type: ExecutionType   // Use backend enum
    name: string
    id: string
  }
  
  // THREE-FIELD STATUS SYSTEM (from TIMELINE_OVERVIEW.md)
  stage: ChunkStage      // "What phase of execution?" - always present
  state: ChunkState      // "Is it still running?" - always present
  status?: ChunkStatus   // "How did it go?" - only when there's something to assess
  
  // Content payload - direct from backend, no assumptions about structure
  content?: any
  
  // Display configuration - matches backend DisplayConfig
  display_config?: {
    component_type: string
    title?: string
    description?: string
    icon?: string
    accent_color?: string
    expandable?: boolean
    start_expanded?: boolean
    show_header?: boolean
    interactive?: boolean
    metadata?: Record<string, any>
    show_in_timeline?: boolean
  }
  
  // Timestamp and sequence for ordering
  timestamp: string
  sequence_id?: number  // Global sequence number for reliable ordering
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

// REMOVE: Legacy conversion function - no longer needed with proper types
// The old convertLegacyEvent function had incorrect assumptions about nested structures