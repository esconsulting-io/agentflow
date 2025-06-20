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
import { ChunkStage, ChunkState, ChunkStatus, ExecutionType } from '@/types/enums'
import { 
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
   * Processes new backend event structure with call_id and execution hierarchy
   */
  const processChunk = (chunk: StreamChunk, message: UnifiedMessage): void => {
    // Process new event structure
    if (isNewEventStructure(chunk)) {
      const event = convertChunkToEvent(chunk)
      addEventToMessage(event, message)
      
      // Update status indicator for start phases using proper enums
      if (chunk.stage === ChunkStage.START) {
        updateStatusIndicator(chunk.execution.name, chunk.execution.type as ExecutionType)
      }
      
      // Clear status indicator for completed phases
      if (chunk.status === ChunkStatus.SUCCESS || chunk.stage === ChunkStage.END) {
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
    // Map backend chunk to three-field status system
    let state = ChunkState.ACTIVE // Default state
    
    // If backend provides state field, use it directly
    if ((chunk as any).state) {
      state = (chunk as any).state as ChunkState
    } else {
      // Default state based on stage
      switch (chunk.stage) {
        case ChunkStage.START:
          state = ChunkState.ACTIVE
          break
        case ChunkStage.END:
        case ChunkStage.RESULT:
          state = ChunkState.COMPLETE
          break
        default:
          state = ChunkState.ACTIVE
      }
    }
    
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
      state: state,                               // "Is it still running?" - always present
      status: chunk.status as ChunkStatus,        // "How did it go?" - optional
      content: chunk.content,  // Use backend content directly
      display_config: chunk.display_config,
      timestamp: chunk.timestamp,
      sequence_id: (chunk as any).sequence_id     // Include sequence_id for ordering
    }
  }
  
  // REMOVED: convertContentToLegacyData and getStatusFromPhase - unused functions
  
  /**
   * Add event to message, handling call grouping and ordering
   * FIXED: Proper content accumulation that preserves assistant message content
   */
  const addEventToMessage = (event: UnifiedTimelineEvent, message: UnifiedMessage): void => {
    // Accumulate text content for agent responses only
    if (event.execution.type === ExecutionType.AGENT && 
        event.stage === ChunkStage.RESULT && 
        event.display_config?.component_type === 'text') {
      
      // FIXED: Simply append new content to existing content
      const newContent = typeof event.content === 'object' && event.content?.content 
        ? event.content.content 
        : (typeof event.content === 'string' ? event.content : '');
      
      // Append new content to existing message content
      message.content = (message.content || '') + newContent;
      
      console.log(`[UnifiedStream] Appended content: "${newContent}" (total length: ${message.content.length})`);
    }

    // Add event to timeline
    message.events.push(event);
    
    console.log(`[UnifiedStream] Added timeline event: ${event.stage} (${event.status}) for call ${event.call_id}`)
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