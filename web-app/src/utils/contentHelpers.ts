/**
 * Content Type Utilities
 * 
 * Centralized utilities for content type detection and validation
 * to eliminate duplicate logic across components.
 */

export const isValidObject = (content: unknown): content is Record<string, any> => {
  return typeof content === 'object' && content !== null
}

export const hasProperty = <T extends string>(
  obj: unknown, 
  prop: T
): obj is Record<T, any> => {
  return isValidObject(obj) && prop in obj
}

export const isObjectWithProperties = <T extends string>(
  content: unknown, 
  ...props: T[]
): content is Record<T, any> => {
  return isValidObject(content) && props.every(prop => prop in content)
}

export const isStringContent = (content: unknown): content is string => {
  return typeof content === 'string'
}

export const isArrayContent = (content: unknown): content is any[] => {
  return Array.isArray(content)
}

// Specific content structure detectors
export const hasNestedContent = (content: unknown): content is { content: any } => {
  return hasProperty(content, 'content')
}

export const hasMessageProperty = (content: unknown): content is { message: string } => {
  return hasProperty(content, 'message')
}

export const hasAssetsProperty = (content: unknown): content is { assets: any[] } => {
  return hasProperty(content, 'assets') && isArrayContent((content as any).assets)
}

export const hasIconProperty = (content: unknown): content is { icon: string } => {
  return hasProperty(content, 'icon')
}

// Progress content specific detectors
export const hasPercentComplete = (content: unknown): content is { percent_complete: number } => {
  return hasProperty(content, 'percent_complete') && typeof (content as any).percent_complete === 'number'
}

export const hasPercentage = (content: unknown): content is { percentage: number } => {
  return hasProperty(content, 'percentage') && typeof (content as any).percentage === 'number'
}

// Safe content extraction helpers
export const extractStringContent = (content: unknown): string => {
  if (isStringContent(content)) {
    return content
  }
  
  if (hasNestedContent(content)) {
    const nested = content.content
    if (isStringContent(nested)) {
      return nested
    }
    return String(nested)
  }
  
  if (isValidObject(content)) {
    return JSON.stringify(content, null, 2)
  }
  
  return String(content)
}

export const extractMessageContent = (content: unknown): string => {
  if (hasMessageProperty(content)) {
    return content.message
  }
  
  return extractStringContent(content)
} 