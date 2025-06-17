// Lightweight helpers that keep the frontend universal-stream code
// free from the legacy `utils/unifiedRegistry.ts`.

export const isStartChunk = (t: string): boolean => t === 'stage_start' || t === 'error'
export const isContentChunk = (t: string): boolean => t === 'stage_content' || t === 'stage_progress'
export const isEndChunk = (t: string): boolean => t === 'stage_end'

export function getDisplayNameForChunk(chunk: any): string {
  // PRIORITY: Backend-provided display title
  if (chunk.display_config?.title) return chunk.display_config.title
  
  // MINIMAL FALLBACKS: Only basic identifiers, no hardcoded display text
  if (chunk.stage) return String(chunk.stage)
  if (chunk.execution?.name) return String(chunk.execution.name)
  return '' // Backend should provide display text
}

export const MANAGED_UNIVERSAL_TYPES = [
  'stage_start',
  'stage_content',
  'stage_progress',
  'stage_end',
  'content',
  'error'
]

// --- Legacy-compat shim (replaces utils/unifiedRegistry.ts) ---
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
    // no-op parser – backend should send structuredResult via DisplayConfig now
    parseContent: undefined,
  }
}

export const getAllManagedChunkTypes = (): string[] => MANAGED_UNIVERSAL_TYPES 