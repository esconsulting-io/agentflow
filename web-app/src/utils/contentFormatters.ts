/**
 * Content Formatting Utilities
 * 
 * Centralized utilities for formatting different types of content
 * to eliminate duplicate formatting logic across components.
 */

import { isValidObject, hasNestedContent, isStringContent, extractStringContent } from './contentHelpers'

export interface ContentFormatOptions {
  pretty?: boolean
  indent?: number
  fallbackText?: string
  preserveStringAsIs?: boolean
}

export function formatChunkContent(
  chunk: any, 
  options: ContentFormatOptions = {}
): string {
  const {
    pretty = true,
    indent = 2,
    fallbackText = '',
    preserveStringAsIs = false
  } = options

  if (!chunk?.content) return fallbackText
  
  const content = chunk.content
  
  // Handle nested content structure like {"content": "actual content"}
  if (hasNestedContent(content)) {
    const nested = content.content
    if (isStringContent(nested)) {
      return preserveStringAsIs ? nested : String(nested)
    }
    return String(nested)
  }
  
  // Handle direct string content
  if (isStringContent(content)) {
    return preserveStringAsIs ? content : content
  }
  
  // Handle object content
  if (isValidObject(content)) {
    return pretty ? JSON.stringify(content, null, indent) : JSON.stringify(content)
  }
  
  return String(content) || fallbackText
}

export function formatDisplayContent(
  content: unknown,
  options: ContentFormatOptions = {}
): string {
  const {
    pretty = true,
    indent = 2,
    fallbackText = ''
  } = options

  if (isStringContent(content)) {
    return content
  }
  
  if (isValidObject(content)) {
    return pretty ? JSON.stringify(content, null, indent) : JSON.stringify(content)
  }
  
  return String(content) || fallbackText
}

export function formatBlockContent(
  block: any,
  options: ContentFormatOptions = {}
): string {
  if (!block?.chunks?.length) return options.fallbackText || ''
  
  if (block.chunks.length === 1) {
    return formatChunkContent(block.chunks[0], options)
  }
  
  // Multiple chunks - combine them
  return block.chunks
    .map((chunk: any) => formatChunkContent(chunk, options))
    .join('\n')
}

export function aggregateTextContent(
  chunks: any[],
  options: { filterEmpty?: boolean } = {}
): string {
  const { filterEmpty = true } = options
  
  const contentParts = chunks.map((chunk: any) => {
    // Handle nested content structure like {"content": "token"}
    if (hasNestedContent(chunk.content)) {
      return chunk.content.content
    }
    
    // Handle direct content
    const content = chunk.content
    return isStringContent(content) ? content : String(content)
  })
  
  if (filterEmpty) {
    return contentParts
      .filter(content => content !== null && content !== undefined && content !== '')
      .join('')
  }
  
  return contentParts.join('')
}

export function formatErrorContent(content: unknown): { message: string; details?: string } {
  if (isStringContent(content)) {
    return { message: content }
  }
  
  if (isValidObject(content)) {
    const obj = content as any
    return {
      message: obj.message || obj.error || 'An error occurred',
      details: obj.details || obj.stack
    }
  }
  
  return { message: String(content) || 'Unknown error occurred' }
}

export function formatProgressMessage(content: unknown): string {
  if (isValidObject(content) && 'message' in content) {
    return String(content.message)
  }
  
  return extractStringContent(content) || 'Processing...'
}

export function formatJsonForDisplay(
  content: unknown,
  options: { maxLength?: number; collapsed?: boolean } = {}
): { formatted: string; shouldTruncate: boolean } {
  const { maxLength = 500, collapsed = false } = options
  
  let formatted: string
  
  if (isStringContent(content)) {
    formatted = content
  } else if (isValidObject(content)) {
    formatted = JSON.stringify(content, null, collapsed ? 0 : 2)
  } else {
    formatted = String(content)
  }
  
  const shouldTruncate = maxLength > 0 && formatted.length > maxLength
  
  if (shouldTruncate && collapsed) {
    formatted = formatted.substring(0, maxLength) + '...'
  }
  
  return { formatted, shouldTruncate }
} 