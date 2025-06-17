/**
 * Unified Event System Types - Updated for New Event Structure
 * 
 * Updated to match the new backend event structure with:
 * - stream_id for timeline grouping
 * - execution hierarchy for infinite nesting
 * - simplified content structure
 * - proper stage/content separation
 */

// web-app/src/types/unifiedEvents.ts
import { v4 as uuidv4 } from 'uuid'
import type { Component } from 'vue'
import { ChunkStage, ChunkStatus, ExecutionType } from './enums'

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
 * for seamless frontend-backend integration.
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
  
  // Stage information - use backend enums
  stage: ChunkStage      // Use backend enum instead of string
  status?: ChunkStatus   // Use backend enum instead of string
  
  // Content payload - direct from backend, no assumptions about structure
  content?: any
  
  // Display configuration - matches backend DisplayConfig
  display_config?: {
    component_type: string
    title?: string
    description?: string
    icon?: string
    priority?: string
    accent_color?: string
    expandable?: boolean
    interactive?: boolean
    collapsible?: boolean
    treatment?: string
    expandable_sections?: {
      [sectionId: string]: {
        expandable: boolean
        default_expanded: boolean
      }
    }
    metadata?: Record<string, any>
    show_in_timeline?: boolean  // Add this critical field
  }
  
  // Timestamp
  timestamp: string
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
  
  // Sort events within each call by timestamp
  for (const [callId, callEvents] of grouped) {
    callEvents.sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())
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
  
  return rootEvents.sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())
}

export function sortEventsByTimestamp(
  events: UnifiedTimelineEvent[]
): UnifiedTimelineEvent[] {
  return [...events].sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())
}

// REMOVE: Legacy conversion function - no longer needed with proper types
// The old convertLegacyEvent function had incorrect assumptions about nested structures