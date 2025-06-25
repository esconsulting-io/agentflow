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
   * Fixed: Exclude final response chunks from timeline events entirely
   */
  const addEventToMessage = (event: UnifiedTimelineEvent, message: UnifiedMessage): void => {
    // Check if this is a final response chunk
    const isFinalResponse = 
      event.display_config?.show_in_timeline === false ||
      (typeof event.content === 'object' && event.content?._is_final_response === true)
    
    // Process final response chunks for content accumulation but DON'T add to timeline
    if (isFinalResponse && event.call_type === ExecutionType.AGENT && event.stage === ChunkStage.RESULT) {
      // Extract final response content
      if (typeof event.content === 'object' && event.content?.final_response) {
        message.content = event.content.final_response
        console.log(`[UnifiedStream] Set final response content: "${message.content.substring(0, 100)}..."`)
      }
      // Don't add final response chunks to timeline events
      return
    }
    
    // For non-final response chunks, accumulate streaming content as before
    if (event.call_type === ExecutionType.AGENT && 
        event.stage === ChunkStage.RESULT && 
        event.display_config?.type === 'text') {
      
      // Extract content safely
      const newContent = typeof event.content === 'object' && event.content?.content 
        ? event.content.content 
        : (typeof event.content === 'string' ? event.content : '')
      
      // Append new content to existing message content
      message.content = (message.content || '') + newContent
      
      console.log(`[UnifiedStream] Appended streaming content: "${newContent}" (total length: ${message.content.length})`)
    }

    // Add all non-final-response events to timeline
    if (!message.events) {
      message.events = []
    }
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
    processChunk
  }
} 