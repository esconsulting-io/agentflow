/**
 * Unified Stream Processing System - Fixed for Flattened Backend Structure
 * 
 * Processes the flattened backend MessageChunk structure with:
 * - call_id, call_type, call_name (no nested execution object)
 * - Three-field status system (stage, state, status)
 * - Simplified content structure
 */

import type { UnifiedMessage, UnifiedTimelineEvent } from '@/types/unifiedEvents'
import { ChunkStage, ChunkState, ChunkStatus, ExecutionType } from '@/types/enums'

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
  const updateStatusIndicator = (callName: string, callType: ExecutionType) => {
    if (statusIndicatorCallback) {
      // Format display name based on execution type and call name
      let displayName = callName
      if (callType === ExecutionType.TOOL) {
        displayName = `🔧 ${callName}`
      } else if (callType === ExecutionType.SUB_AGENT) {
        displayName = `🤖 ${callName}`
      }
      
      statusIndicatorCallback(displayName, callName)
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
   * THE UNIVERSAL CHUNK PROCESSOR - Fixed for Flattened Structure!
   * 
   * Processes flattened backend MessageChunk structure directly
   */
  const processChunk = (chunk: any, message: UnifiedMessage): void => {
    // Validate chunk has required fields
    if (!isValidChunk(chunk)) {
      console.warn('[UnifiedStream] Invalid chunk format:', chunk)
      return
    }
    
    const event = convertChunkToEvent(chunk)
    addEventToMessage(event, message)
    
    // Update status indicator for start phases
    if (chunk.stage === ChunkStage.START) {
      updateStatusIndicator(chunk.call_name, chunk.call_type as ExecutionType)
    }
    
    // Clear status indicator for completed phases
    if (chunk.status === ChunkStatus.SUCCESS || chunk.stage === ChunkStage.END) {
      clearStatusIndicator()
    }
  }
  
  /**
   * Convert backend chunk to UnifiedTimelineEvent
   * Fixed: Handle flattened structure directly
   */
  const convertChunkToEvent = (chunk: any): UnifiedTimelineEvent => {
    // Map backend chunk to frontend event (1:1 mapping now)
    return {
      conversation_id: chunk.conversation_id,
      message_id: chunk.message_id,
      call_id: chunk.call_id,
      parent_call_id: chunk.parent_call_id,
      root_call_id: chunk.root_call_id,
      call_type: chunk.call_type as ExecutionType,
      call_name: chunk.call_name,
      stage: chunk.stage as ChunkStage,
      state: chunk.state as ChunkState,
      status: chunk.status as ChunkStatus,
      content: chunk.content,
      display_config: chunk.display_config,
      timestamp: chunk.timestamp,
      sequence_id: chunk.sequence_id
    }
  }
  
  /**
   * Add event to message, handling content accumulation
   * Fixed: Proper content accumulation for agent responses
   */
  const addEventToMessage = (event: UnifiedTimelineEvent, message: UnifiedMessage): void => {
    // Accumulate text content for agent responses only
    if (event.call_type === ExecutionType.AGENT && 
        event.stage === ChunkStage.RESULT && 
        event.display_config?.type === 'text') {
      
      // Extract content safely
      const newContent = typeof event.content === 'object' && event.content?.content 
        ? event.content.content 
        : (typeof event.content === 'string' ? event.content : '')
      
      // Append new content to existing message content
      message.content = (message.content || '') + newContent
      
      console.log(`[UnifiedStream] Appended content: "${newContent}" (total length: ${message.content.length})`)
    }

    // Add event to timeline
    message.events.push(event)
    
    console.log(`[UnifiedStream] Added timeline event: ${event.stage} (${event.status}) for call ${event.call_id}`)
  }
  
  /**
   * Check if chunk has all required fields
   */
  const isValidChunk = (chunk: any): boolean => {
    return chunk.conversation_id && 
           chunk.message_id && 
           chunk.call_id && 
           chunk.root_call_id &&
           chunk.call_type &&
           chunk.call_name &&
           chunk.stage
  }
  
  return {
    processChunk,
    setStatusCallback,
    clearStatusIndicator
  }
} 