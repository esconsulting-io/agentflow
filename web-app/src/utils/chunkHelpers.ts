// Lightweight helpers that keep the frontend universal-stream code clean

export const isEndChunk = (t: string): boolean => t === 'stage_end' || t === 'result'
export const isStartChunk = (t: string): boolean => t === 'stage_start' || t === 'error'

export function getDisplayNameForChunk(chunk: any): string {
  // PRIORITY: Backend-provided display title
  if (chunk.display_config?.title) return chunk.display_config.title
  
  // MINIMAL FALLBACKS: Only basic identifiers, no hardcoded display text
  if (chunk.stage) return String(chunk.stage)
  if (chunk.execution?.name) return String(chunk.execution.name)
  return '' // Backend should provide display text
}

export const MANAGED_UNIVERSAL_TYPES = [
  'tool_call', 'planning', 'reasoning', 'reflection', 
  'retrieval', 'research', 'response', 'sub_agent'
]

// --- Stage processor factory for dynamic components ---
export const getStageProcessor = (
  chunkType: string,
  stageType?: string,
): any => {
  const type = stageType ?? chunkType ?? 'unknown'
  return {
    type,
    displayName: {
      streaming: '', // Backend should provide display text
      completed: '', // Backend should provide display text
    },
    // Backend should send structured content via DisplayConfig
    parseContent: undefined,
  }
}

export const getAllManagedChunkTypes = (): string[] => MANAGED_UNIVERSAL_TYPES 