/**
 * Unified Stream Processing System - Updated for Call Hierarchy
 * 
 * Processes the new backend event structure with:
 * - call_id for timeline grouping
 * - execution hierarchy for infinite nesting
 * - simplified content structure
 * - stage/content separation
 */

import type { StreamChunk } from '@/types/api/universal-types'
import type { UnifiedMessage, UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { ChunkStage, ChunkStatus, ExecutionType } from '@/types/enums'
import { 
  createUnifiedEvent,
  groupEventsByCall,
  sortEventsByTimestamp
} from '@/types/unifiedEvents'

export function useUnifiedStream() {
  
  // Status indicator callback - will be set by the calling component
  let statusIndicatorCallback: ((name: string | null, icon?: string) => void) | null = null
  
  /**
   * Set status indicator callback
   */
  const setStatusCallback = (callback: (name: string | null, icon?: string) => void) => {
    statusIndicatorCallback = callback
  }
  
  /**
   * Update status indicator
   */
  const updateStatusIndicator = (stageName: string, executionType: ExecutionType) => {
    if (statusIndicatorCallback) {
      // Format display name based on execution type and stage name
      let displayName = stageName
      if (executionType === ExecutionType.TOOL) {
        displayName = `🔧 ${stageName}`
      } else if (executionType === ExecutionType.SUB_AGENT) {
        displayName = `🤖 ${stageName}`
      }
      
      statusIndicatorCallback(displayName, stageName)
    }
  }
  
  /**
   * Clear status indicator  
   */
  const clearStatusIndicator = () => {
    if (statusIndicatorCallback) {
      statusIndicatorCallback(null)
    }
  }
  
  /**
   * THE UNIVERSAL CHUNK PROCESSOR - Updated for New Event Structure!
   * 
   * Processes new backend event structure with stream_id and execution hierarchy
   */
  const processChunk = (chunk: StreamChunk, message: UnifiedMessage): void => {
    // Handle legacy chunks by converting them first
    if (isLegacyChunk(chunk)) {
      console.warn('[UnifiedStream] Legacy chunk format deprecated, skipping:', chunk)
      return
    }
    
    // Process new event structure
    if (isNewEventStructure(chunk)) {
      const event = convertChunkToEvent(chunk)
      addEventToMessage(event, message)
      
      // Update status indicator for start phases using proper enums
      if (chunk.stage === ChunkStage.START) {
        updateStatusIndicator(chunk.execution.name, chunk.execution.type as ExecutionType)
      }
      
      // Clear status indicator for completed phases
      if (chunk.status === ChunkStatus.COMPLETED || chunk.stage === ChunkStage.END) {
        clearStatusIndicator()
      }
      
      return
    }
    
    console.warn('[UnifiedStream] Unknown chunk format:', chunk)
  }
  
  /**
   * Convert new backend chunk to UnifiedTimelineEvent
   * FIXED: Use backend content directly, no nested assumptions
   */
  const convertChunkToEvent = (chunk: StreamChunk): UnifiedTimelineEvent => {
    return {
      conversation_id: chunk.conversation_id,
      message_id: chunk.message_id,
      call_id: chunk.call_id,
      parent_call_id: chunk.parent_call_id,
      root_call_id: chunk.root_call_id,
      execution: {
        type: chunk.execution.type as ExecutionType,  // Cast to enum
        name: chunk.execution.name,
        id: chunk.execution.id
      },
      stage: chunk.stage as ChunkStage,           // Cast to enum
      status: chunk.status as ChunkStatus,        // Cast to enum
      content: chunk.content,  // Use backend content directly
      display_config: chunk.display_config,
      timestamp: chunk.timestamp
    }
  }
  
  /**
   * Convert new content structure to legacy data format for backward compatibility
   */
  const convertContentToLegacyData = (chunk: StreamChunk): any => {
    const legacyData: any = {}
    
    if (!chunk.content) return legacyData
   
    if (chunk.content.type === 'result') {
      if (typeof chunk.content.data === 'string') {
        legacyData.content = chunk.content.data
      } else {
        legacyData.result = chunk.content.data
      }
    } else if (chunk.content.type === 'arguments') {
      legacyData.toolData = {
        name: chunk.stage,
        arguments: chunk.content.data
      }
    } else if (chunk.content.type === 'progress') {
      legacyData.progressMessages = [{
        message: chunk.content.data?.message || 'Progress update',
        timestamp: chunk.timestamp
      }]
    }
    
    return legacyData
  }
  
  /**
   * Get status from phase for legacy compatibility
   */
  const getStatusFromPhase = (phase: string): 'streaming' | 'completed' | 'error' => {
    switch (phase) {
      case 'start':
      case 'content':
      case 'progress':
        return 'streaming'
      case 'end':
        return 'completed'
      default:
        return 'streaming'
    }
  }
  
  /**
   * Add event to message, handling call grouping and ordering
   * FIXED: Simplified content accumulation using proper enum comparisons
   */
  const addEventToMessage = (event: UnifiedTimelineEvent, message: UnifiedMessage): void => {
    // Accumulate text content for agent responses only
    if (event.execution.type === ExecutionType.AGENT && 
        event.stage === ChunkStage.RESULT && 
        event.display_config?.component_type === 'text') {
      
      // Get all previous content for this call
      const previousContent = message.events
        .filter(e => 
          e.execution.type === ExecutionType.AGENT && 
          e.call_id === event.call_id && 
          e.stage === ChunkStage.RESULT && 
          e.display_config?.component_type === 'text'
        )
        .map(e => typeof e.content === 'string' ? e.content : '')
        .join('');
      
      // Add new content
      const newContent = typeof event.content === 'string' ? event.content : '';
      
      // Set accumulated content
      message.content = previousContent + newContent;
    }

    // Add event to timeline
    message.events.push(event);
    
    console.log(`[UnifiedStream] Added timeline event: ${event.stage} (${event.status}) for call ${event.call_id}`)
  }
  
  /**
   * Check if chunk is using legacy format
   */
  const isLegacyChunk = (chunk: any): boolean => {
    // Legacy chunks have phase/stage_type fields but not the new structure
    return (chunk.phase || chunk.type) && chunk.stage_type && !chunk.call_id
  }
  
  /**
   * Check if chunk is using new event structure
   */
  const isNewEventStructure = (chunk: any): boolean => {
    return chunk.execution && 
           chunk.stage && 
           chunk.conversation_id && 
           chunk.message_id && 
           chunk.call_id && 
           chunk.root_call_id
  }
  
  /**
   * Get events grouped by call for timeline rendering
   */
  const getGroupedEvents = (message: UnifiedMessage): Map<string, UnifiedTimelineEvent[]> => {
    return groupEventsByCall(message.events)
  }
  
  /**
   * Get sorted events for timeline display
   */
  const getSortedEvents = (message: UnifiedMessage): UnifiedTimelineEvent[] => {
    return sortEventsByTimestamp(message.events)
  }
  
  return {
    processChunk,
    setStatusCallback,
    getGroupedEvents,
    getSortedEvents,
    clearStatusIndicator
  }
} 