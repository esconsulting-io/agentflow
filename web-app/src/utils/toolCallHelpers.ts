/**
 * Tool Call Helpers
 * 
 * Utility functions for working with standardized enriched OpenAI tool call format.
 * These helpers abstract the format details and provide clean interfaces for components.
 */

import type { ToolCall, ToolCallData } from '@/types/api/request-response';
import { extractToolCallData, isSubAgentCall } from '@/types/api/request-response';

/**
 * Extract clean tool call data from enriched OpenAI format
 * Handles argument parsing and provides consistent interface
 */
export function getToolCallData(toolCall: ToolCall): ToolCallData {
  return extractToolCallData(toolCall);
}

/**
 * Check if a tool call is a sub-agent call
 */
export function isSubAgent(toolCall: ToolCall): boolean {
  return isSubAgentCall(toolCall);
}

/**
 * Get tool call ID for use as component key
 */
export function getToolCallId(toolCall: ToolCall): string {
  return toolCall.id;
}

/**
 * Get tool name from tool call
 */
export function getToolName(toolCall: ToolCall): string {
  return toolCall.function.name;
}

/**
 * Get parsed tool arguments
 */
export function getToolArguments(toolCall: ToolCall): Record<string, any> | string {
  const data = getToolCallData(toolCall);
  return data.arguments;
}

/**
 * Get tool execution context
 */
export function getToolContext(toolCall: ToolCall) {
  return toolCall._context;
}

/**
 * Get tool type (regular or sub_agent)
 */
export function getToolType(toolCall: ToolCall): 'regular' | 'sub_agent' {
  return toolCall._context?.tool_type || 'regular';
}

/**
 * Get batch ID if tool call is part of a batch
 */
export function getBatchId(toolCall: ToolCall): string | null {
  return toolCall._context?.batch_id || null;
}

/**
 * Check if tool call is part of a batch
 */
export function isBatchCall(toolCall: ToolCall): boolean {
  return !!getBatchId(toolCall);
}

/**
 * Get conversation ID from tool call context
 */
export function getConversationId(toolCall: ToolCall): string | undefined {
  return toolCall._context?.conversation_id;
}

/**
 * Get execution level from tool call context
 */
export function getExecutionLevel(toolCall: ToolCall): string | undefined {
  return toolCall._context?.execution_level;
}

/**
 * Group tool calls by batch ID
 * Returns map of batch_id -> tool calls
 */
export function groupToolCallsByBatch(toolCalls: ToolCall[]): Record<string, ToolCall[]> {
  const batches: Record<string, ToolCall[]> = {};
  
  for (const toolCall of toolCalls) {
    const batchId = getBatchId(toolCall) || `single_${toolCall.id}`;
    if (!batches[batchId]) {
      batches[batchId] = [];
    }
    batches[batchId].push(toolCall);
  }
  
  return batches;
}

/**
 * Filter tool calls by type
 */
export function filterToolCallsByType(
  toolCalls: ToolCall[], 
  type: 'regular' | 'sub_agent'
): ToolCall[] {
  return toolCalls.filter(toolCall => getToolType(toolCall) === type);
}

/**
 * Get sub-agent tool calls only
 */
export function getSubAgentCalls(toolCalls: ToolCall[]): ToolCall[] {
  return filterToolCallsByType(toolCalls, 'sub_agent');
}

/**
 * Get regular tool calls only
 */
export function getRegularToolCalls(toolCalls: ToolCall[]): ToolCall[] {
  return filterToolCallsByType(toolCalls, 'regular');
}

/**
 * Pretty print tool arguments for display
 */
export function formatToolArguments(toolCall: ToolCall): string {
  const args = getToolArguments(toolCall);
  
  if (typeof args === 'string') {
    try {
      // Try to format as JSON if it's a JSON string
      const parsed = JSON.parse(args);
      return JSON.stringify(parsed, null, 2);
    } catch {
      // Return as-is if not valid JSON
      return args;
    }
  } else if (typeof args === 'object') {
    return JSON.stringify(args, null, 2);
  } else {
    return String(args);
  }
}

/**
 * Create a display-friendly tool call summary
 */
export function getToolCallSummary(toolCall: ToolCall): string {
  const name = getToolName(toolCall);
  const args = getToolArguments(toolCall);
  const type = getToolType(toolCall);
  
  const argSummary = typeof args === 'object' && args !== null
    ? Object.keys(args).join(', ')
    : String(args).substring(0, 50);
    
  const typeLabel = type === 'sub_agent' ? '[Sub-Agent]' : '[Tool]';
  
  return `${typeLabel} ${name}(${argSummary})`;
}

/**
 * Check if tool call has specific context field
 */
export function hasContextField(toolCall: ToolCall, field: string): boolean {
  return !!(toolCall._context && field in toolCall._context);
}

/**
 * Get context field value with optional default
 */
export function getContextField<T = any>(
  toolCall: ToolCall, 
  field: string, 
  defaultValue?: T
): T | undefined {
  return toolCall._context?.[field] ?? defaultValue;
} 