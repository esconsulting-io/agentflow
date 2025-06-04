import type { BaseStreamChunk, StreamChunk, ExecutionContext } from '@/types/api'

/**
 * Utility composable for working with stream chunks that include execution_context
 */
export function useChunkUtils() {
  
  /**
   * Extract agent name from chunk execution context
   */
  const getAgentName = (chunk: any): string => {
    // Backend provides agent_name directly on the chunk object
    if (chunk.agent_name) {
      return chunk.agent_name;
    }
    
    // Fallback to execution_context.agent_name if it exists (for backward compatibility)
    if (chunk.execution_context?.agent_name) {
      return chunk.execution_context.agent_name;
    }
    
    // Fallback to agent property if it exists
    if (chunk.agent) {
      return chunk.agent;
    }
    
    return 'Unknown';
  }

  /**
   * Extract conversation ID from chunk execution context
   */
  const getConversationId = (chunk: any): string => {
    return chunk.execution_context?.conversation_id || ''
  }

  /**
   * Extract message ID from chunk execution context
   */
  const getMessageId = (chunk: any): string => {
    return chunk.execution_context?.message_id || ''
  }

  /**
   * Extract call ID from chunk execution context
   */
  const getCallId = (chunk: any): string => {
    return chunk.execution_context?.call_id || ''
  }

  /**
   * Extract run ID from chunk execution context
   */
  const getRunId = (chunk: any): string => {
    return chunk.execution_context?.run_id || ''
  }

  /**
   * Extract tool name from chunk execution context
   */
  const getToolName = (chunk: any): string | undefined => {
    return chunk.execution_context?.tool_name
  }

  /**
   * Extract tool call ID from chunk execution context
   */
  const getToolCallId = (chunk: any): string | undefined => {
    return chunk.execution_context?.tool_call_id
  }

  /**
   * Extract execution level from chunk execution context
   */
  const getExecutionLevel = (chunk: any): string | undefined => {
    return chunk.execution_context?.execution_level
  }

  /**
   * Check if chunk is from a tool execution
   */
  const isToolChunk = (chunk: StreamChunk): boolean => {
    const toolChunkTypes = ['tool_start', 'tool_end']
    return toolChunkTypes.includes(chunk.type)
  }

  /**
   * Check if chunk is from planning phase
   */
  const isPlanningChunk = (chunk: StreamChunk): boolean => {
    const planningChunkTypes = ['planning_start', 'planning_step', 'planning_end', 'planning_final']
    return planningChunkTypes.includes(chunk.type)
  }

  /**
   * Check if chunk is from thinking phase
   */
  const isThinkingChunk = (chunk: StreamChunk): boolean => {
    const thinkingChunkTypes = ['thinking_start', 'thinking_step', 'thinking_end']
    return thinkingChunkTypes.includes(chunk.type)
  }

  /**
   * Check if chunk is from reflection phase
   */
  const isReflectionChunk = (chunk: StreamChunk): boolean => {
    const reflectionChunkTypes = ['reflection_start', 'reflection_step', 'reflection_end']
    return reflectionChunkTypes.includes(chunk.type)
  }

  /**
   * Check if chunk is from sub-agent execution
   */
  const isSubAgentChunk = (chunk: StreamChunk): boolean => {
    const subAgentChunkTypes = ['sub_agent_start', 'sub_agent_step', 'sub_agent_end', 'sub_agent_final_response']
    return subAgentChunkTypes.includes(chunk.type) || 
           getExecutionLevel(chunk) === 'sub_agent'
  }

  /**
   * Check if chunk is a content chunk
   */
  const isContentChunk = (chunk: StreamChunk): boolean => {
    return chunk.type === 'content'
  }

  /**
   * Check if chunk is an error chunk
   */
  const isErrorChunk = (chunk: StreamChunk): boolean => {
    return chunk.type === 'error'
  }

  /**
   * Check if chunk is a status chunk
   */
  const isStatusChunk = (chunk: StreamChunk): boolean => {
    return chunk.type === 'status'
  }

  /**
   * Get a safe display name for an agent from chunk
   */
  const getAgentDisplayName = (chunk: any): string => {
    const agentName = getAgentName(chunk)
    
    // Format agent names for better display
    if (agentName === 'MasterAgent') {
      return 'Assistant'
    }
    
    return agentName.replace(/([A-Z])/g, ' $1').trim()
  }

  /**
   * Create a unique key for timeline grouping
   */
  const getTimelineGroupKey = (chunk: any): string => {
    const executionContext = chunk.execution_context
    
    if (isToolChunk(chunk as StreamChunk)) {
      return `tool_${getToolCallId(chunk) || getCallId(chunk)}`
    }
    
    if (isPlanningChunk(chunk as StreamChunk)) {
      return `planning_${getCallId(chunk)}`
    }
    
    if (isThinkingChunk(chunk as StreamChunk)) {
      return `thinking_${getCallId(chunk)}`
    }
    
    if (isReflectionChunk(chunk as StreamChunk)) {
      return `reflection_${getCallId(chunk)}`
    }
    
    return `general_${getCallId(chunk)}`
  }

  /**
   * Extract error information from error chunks
   */
  const getErrorInfo = (chunk: any) => {
    if (chunk.type === 'error') {
      return {
        message: chunk.error?.message || 'Unknown error',
        type: chunk.error?.type || 'Error',
        details: chunk.error?.details,
        toolName: chunk.tool_name || chunk.name,
        toolCallId: chunk.tool_call_id
      }
    }
    return null
  }

  /**
   * Check if execution context indicates this is a retry/refinement
   */
  const isRefinementContext = (chunk: any): boolean => {
    return (chunk.execution_context?.current_depth || 0) > 1
  }

  return {
    // Extraction functions
    getAgentName,
    getConversationId,
    getMessageId,
    getCallId,
    getRunId,
    getToolName,
    getToolCallId,
    getExecutionLevel,
    
    // Type checking functions
    isToolChunk,
    isPlanningChunk,
    isThinkingChunk,
    isReflectionChunk,
    isSubAgentChunk,
    isContentChunk,
    isErrorChunk,
    isStatusChunk,
    
    // Display and grouping utilities
    getAgentDisplayName,
    getTimelineGroupKey,
    getErrorInfo,
    isRefinementContext
  }
} 