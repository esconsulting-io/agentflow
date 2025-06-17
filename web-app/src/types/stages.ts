// Universal stage types - these are the stage_type values in universal chunks
export const UNIVERSAL_STAGE_TYPES = {
  PLANNING: 'planning',
  REASONING: 'reasoning',
  REFLECTION: 'reflection',
  TOOL_CALL: 'tool_call',
  RETRIEVAL: 'retrieval',
  RESEARCH: 'research',
  RESPONSE: 'response',
  SUB_AGENT: 'sub_agent',
  ERROR: 'error'
} as const;

export type UniversalStageType = typeof UNIVERSAL_STAGE_TYPES[keyof typeof UNIVERSAL_STAGE_TYPES];

// For backward compatibility, export as STAGE_TYPES as well
export const STAGE_TYPES = UNIVERSAL_STAGE_TYPES;
export type StageType = UniversalStageType; 