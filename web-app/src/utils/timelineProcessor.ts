/**
 * Timeline Data Processing Layer
 * 
 * This module implements the suggested 4-layer architecture:
 * 1. Data Normalization Layer - Transform raw chunks into structured objects
 * 2. Execution Tree Builder - Construct nested hierarchy of execution containers  
 * 3. Status Resolution Engine - Determine display status for each execution block
 * 4. Component Data Preparation - Prepare data for Vue components
 */

import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { ChunkStage, ChunkState, ChunkStatus, ExecutionType } from '@/types/enums'

// =============================================================================
// 🧱 1. DATA NORMALIZATION LAYER
// =============================================================================

export interface NormalizedEvents {
  filtered: UnifiedTimelineEvent[]
  byCallId: Map<string, UnifiedTimelineEvent[]>
  timestamps: Map<string, { start: Date; end: Date }>
}

/**
 * Transform raw backend chunks into structured, frontend-friendly objects.
 * 
 * Logic:
 * - Filter out system start and end chunks (but keep progress container chunks)
 * - Group by call_id  
 * - Link parent/child via parent_call_id
 * - Sort by timestamp
 * - Identify root-level vs. nested events
 */
export function normalizeTimelineEvents(rawEvents: UnifiedTimelineEvent[]): NormalizedEvents {
  // Step 1: Filter events according to simplified rules
  const filtered = rawEvents.filter(event => {
    // FILTER OUT: System START/END chunks (component_type: "system")
    if (event.stage === ChunkStage.START || event.stage === ChunkStage.END) {
      // KEEP: Progress container START/END chunks (component_type: "progress_container")
      if (event.display_config?.component_type === 'progress_container') {
        return true
      }
      // FILTER OUT: All other START/END chunks (system chunks)
      return false
    }
    
    // KEEP: All other chunks (INPUT, RESULT, PROGRESS)
    return event.display_config?.show_in_timeline !== false
  })
  
  // Step 2: Group by call_id and sort by timestamp
  const byCallId = new Map<string, UnifiedTimelineEvent[]>()
  for (const event of rawEvents) { // Use ALL events for grouping (including hidden ones)
    const callId = event.call_id
    if (!byCallId.has(callId)) {
      byCallId.set(callId, [])
    }
    byCallId.get(callId)!.push(event)
  }
  
  // Sort events within each call by sequence_id, fallback to timestamp
  for (const [, events] of byCallId) {
    events.sort((a, b) => {
      // Primary sort: sequence_id (if available)
      if (a.sequence_id !== undefined && b.sequence_id !== undefined) {
        return a.sequence_id - b.sequence_id
      }
      // Fallback sort: timestamp
      return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    })
  }
  
  // Step 3: Build parent-child hierarchy
  const hierarchy = new Map<string, string[]>()
  for (const event of rawEvents) {
    if (event.parent_call_id) {
      if (!hierarchy.has(event.parent_call_id)) {
        hierarchy.set(event.parent_call_id, [])
      }
      if (!hierarchy.get(event.parent_call_id)!.includes(event.call_id)) {
        hierarchy.get(event.parent_call_id)!.push(event.call_id)
      }
    }
  }
  
  // Step 4: Calculate execution timestamps
  const timestamps = new Map<string, { start: Date; end: Date }>()
  for (const [callId, events] of byCallId) {
    if (events.length > 0) {
      timestamps.set(callId, {
        start: new Date(events[0].timestamp),
        end: new Date(events[events.length - 1].timestamp)
      })
    }
  }
  
  return {
    filtered,
    byCallId,
    timestamps
  }
}

// =============================================================================
// 🧩 2. EXECUTION TREE BUILDER
// =============================================================================

export interface ExecutionContainer {
  callId: string
  allEvents: UnifiedTimelineEvent[]
  visibleEvents: UnifiedTimelineEvent[]
  executionType: ExecutionType
  executionName: string
  status: ExecutionStatus
  icon?: string // Icon from START chunk display config
  startTime: Date
  endTime?: Date
  duration?: number
  defaultExpanded: boolean
  childContainers: ExecutionContainer[]
  progressEvents: UnifiedTimelineEvent[]
  inputEvents: UnifiedTimelineEvent[]
  resultEvents: UnifiedTimelineEvent[]
}

export interface MasterAgentResponse {
  callId: string
  accumulatedText: string
  allEvents: UnifiedTimelineEvent[]
  status: ExecutionStatus
}

export interface ProcessedTimeline {
  executionContainers: ExecutionContainer[]
  masterAgentResponse: MasterAgentResponse | null
}

/**
 * Construct the timeline's nested hierarchy of execution containers.
 * 
 * Logic:
 * - Each Execution Container represents a call group (call_id)
 * - Children are: Input/Result blocks + Nested Progress containers
 * - Progress chunks are special: they're part of a container but treated as subcomponents
 */
export function buildExecutionTree(normalized: NormalizedEvents): ProcessedTimeline {
  const containers: ExecutionContainer[] = []
  let masterAgentResponse: MasterAgentResponse | null = null
  
  // Build local hierarchy from events
  const localHierarchy = new Map<string, string[]>()
  for (const events of normalized.byCallId.values()) {
    for (const event of events) {
      if (event.parent_call_id) {
        if (!localHierarchy.has(event.parent_call_id)) {
          localHierarchy.set(event.parent_call_id, [])
        }
        if (!localHierarchy.get(event.parent_call_id)!.includes(event.call_id)) {
          localHierarchy.get(event.parent_call_id)!.push(event.call_id)
        }
      }
    }
  }
  
  // Step 1: Create execution containers for Tools, Sub-Agents, Sub-Tools, and Progress containers
  for (const [callId, allEvents] of normalized.byCallId) {
    const firstEvent = allEvents[0]
    if (!firstEvent) continue
    
    // Create containers for regular Tools and Sub-Agents
    if (firstEvent.execution.type === ExecutionType.TOOL || 
        firstEvent.execution.type === ExecutionType.SUB_AGENT ||
        firstEvent.execution.type === ExecutionType.SUB_TOOL) {
      
      const container = createExecutionContainer(callId, allEvents, normalized)
      containers.push(container)
      
    } else if (firstEvent.execution.type === ExecutionType.AGENT && 
               firstEvent.execution.name === 'MasterAgent') {
      
      // Only create Master Agent response if there are actual RESULT chunks with content
      const hasResultContent = allEvents.some(e => 
        e.stage === ChunkStage.RESULT && 
        e.content &&
        typeof e.content === 'object' && 
        'content' in e.content &&
        typeof e.content.content === 'string' &&
        e.content.content.length > 0
      )
      
      if (hasResultContent) {
        masterAgentResponse = createMasterAgentResponse(callId, allEvents)
      }
    }
  }
  
  // Step 2: Build nested hierarchy (containers within containers)
  const rootContainers = buildContainerHierarchy(containers)
  
  // Step 3: Sort by chronological order
  rootContainers.sort((a, b) => a.startTime.getTime() - b.startTime.getTime())
  
  return {
    executionContainers: rootContainers,
    masterAgentResponse
  }
}

function createExecutionContainer(
  callId: string,
  allEvents: UnifiedTimelineEvent[],
  normalized: NormalizedEvents
): ExecutionContainer {
  const firstEvent = allEvents[0]
  const visibleEvents = allEvents.filter(e => normalized.filtered.includes(e))
  const timestamps = normalized.timestamps.get(callId)!
  
  // Extract icon from START chunk's display config
  const startChunk = allEvents.find(e => e.stage === ChunkStage.START)
  const containerIcon = startChunk?.display_config?.icon
  
  // Only include events that belong directly to this container (not to child containers)
  // This filters out progress events that belong to child progress containers
  const directEvents = visibleEvents.filter(e => e.call_id === callId)
  
  // Use sequence_id for reliable ordering, fallback to timestamp
  const chronologicalEvents = directEvents
    .sort((a, b) => {
      // Primary sort: sequence_id (if available)
      if (a.sequence_id !== undefined && b.sequence_id !== undefined) {
        return a.sequence_id - b.sequence_id
      }
      // Fallback sort: timestamp
      return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    })
  
  return {
    callId,
    allEvents,
    visibleEvents: chronologicalEvents, // Only direct events, no child container events
    executionType: firstEvent.execution.type,
    executionName: firstEvent.execution.name,
    status: resolveExecutionStatus(allEvents),
    icon: containerIcon, // Icon from START chunk
    startTime: timestamps.start,
    endTime: timestamps.end,
    duration: timestamps.end.getTime() - timestamps.start.getTime(),
    defaultExpanded: shouldAutoExpand(allEvents, false),
    childContainers: [], // Will be populated by buildContainerHierarchy
    progressEvents: directEvents.filter(e => e.stage === ChunkStage.PROGRESS),
    inputEvents: directEvents.filter(e => e.stage === ChunkStage.INPUT),
    resultEvents: directEvents.filter(e => e.stage === ChunkStage.RESULT)
  }
}

function createMasterAgentResponse(callId: string, allEvents: UnifiedTimelineEvent[]): MasterAgentResponse {
  const resultEvents = allEvents.filter(e => e.stage === ChunkStage.RESULT)
  
  const accumulatedText = resultEvents
    .filter(e => {
      const content = e.content
      return typeof content === 'object' && 
             content !== null && 
             'content' in content && 
             typeof content.content === 'string'
    })
    .map(e => (e.content as any).content)
    .join('')
  
  return {
    callId,
    accumulatedText,
    allEvents,
    status: resolveExecutionStatus(allEvents)
  }
}

function buildContainerHierarchy(
  containers: ExecutionContainer[]
): ExecutionContainer[] {
  const containerMap = new Map<string, ExecutionContainer>()
  const rootContainers: ExecutionContainer[] = []
  
  // Create lookup map
  for (const container of containers) {
    containerMap.set(container.callId, container)
  }
  
  // Build parent-child relationships - FIXED: More robust approach
  for (const container of containers) {
    // Check if this container has a parent by looking at its first event's parent_call_id
    const parentCallId = container.allEvents[0]?.parent_call_id
    
    if (parentCallId && containerMap.has(parentCallId)) {
      // This container has a parent - add it as a child
      const parent = containerMap.get(parentCallId)!
      parent.childContainers.push(container)
      // FIXED: Don't add nested containers to root level
    } else {
      // This container has no parent (or parent not found) - it's a root container
      rootContainers.push(container)
    }
  }
  
  return rootContainers
}

// =============================================================================
// 🧮 3. STATUS RESOLUTION ENGINE
// =============================================================================

export interface ExecutionStatus {
  type: 'pending' | 'running' | 'completed' | 'error' | 'warning' | 'streaming'
  text: string
  color: string
  icon?: string
  progress?: number
}

/**
 * Determine what status should be displayed for each execution block.
 * 
 * Logic:
 * - Use status if present and not neutral
 * - Else fall back to state  
 * - Track latest chunk per group to determine up-to-date status
 */
export function resolveExecutionStatus(events: UnifiedTimelineEvent[]): ExecutionStatus {
  if (!events.length) {
    return { type: 'pending', text: 'pending', color: 'gray' }
  }
  
  // THREE-FIELD STATUS SYSTEM (from TIMELINE_OVERVIEW.md)
  // Priority: status (quality assessment) > state (execution state) > stage (phase)
  
  // 1. Check for explicit status assessment when available
  const statusChunk = events.find(c => c.status && c.status !== ChunkStatus.NEUTRAL)
  if (statusChunk) {
    switch (statusChunk.status) {
      case ChunkStatus.SUCCESS:
        return { type: 'completed', text: 'completed', color: 'emerald' }
      case ChunkStatus.ERROR:
        return { type: 'error', text: 'error', color: 'red' }
      case ChunkStatus.WARNING:
      case ChunkStatus.PARTIAL:
        return { type: 'warning', text: 'warning', color: 'yellow' }
      default:
        break
    }
  }
  
  // 2. Fall back to execution state for active items
  const latestChunk = events[events.length - 1]
  if (latestChunk) {
    switch (latestChunk.state) {
      case ChunkState.ACTIVE:
        return { type: 'running', text: 'running', color: 'blue' }
      case ChunkState.COMPLETE:
        return { type: 'completed', text: 'completed', color: 'emerald' }
      case ChunkState.TIMEOUT:
      case ChunkState.CANCELLED:
        return { type: 'error', text: 'error', color: 'red' }
      case ChunkState.PENDING:
        return { type: 'pending', text: 'pending', color: 'gray' }
      default:
        return { type: 'pending', text: 'pending', color: 'gray' }
    }
  }
  
  return { type: 'pending', text: 'pending', color: 'gray' }
}

function shouldAutoExpand(events: UnifiedTimelineEvent[], isNested: boolean): boolean {
  // SIMPLIFIED: Everything defaults to collapsed
  // Backend controls expansion via start_expanded in display_config
  return false
}

// =============================================================================
// 🖼️ 4. COMPONENT DATA PREPARATION  
// =============================================================================

/**
 * Main entry point - processes raw events into component-ready data structure
 */
export function processTimelineEvents(rawEvents: UnifiedTimelineEvent[]): ProcessedTimeline {
  const normalized = normalizeTimelineEvents(rawEvents)
  return buildExecutionTree(normalized)
} 