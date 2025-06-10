import { Component } from 'vue';
import { 
  DocumentTextIcon,
  LightBulbIcon,
  MagnifyingGlassIcon,
  CircleStackIcon,
  CodeBracketIcon
} from '@heroicons/vue/24/outline';

// Import content display components
import PlanningDisplay from '@/components/shared/content/PlanningDisplay.vue';
import ReasoningDisplay from '@/components/shared/content/ReasoningDisplay.vue';
import ReflectionDisplay from '@/components/shared/content/ReflectionDisplay.vue';

/**
 * Stage Configuration Interface
 * Defines everything needed to display a stage consistently
 */
export interface StageConfig {
  type: string;                    // Backend stage type identifier
  displayName: {
    streaming: string;             // "Planning...", "Thinking...", "Retrieving knowledge..."
    completed: string;             // "Generated a plan", "Thought for a few seconds", "Retrieved knowledge"
  };
  icon: Component;                 // HeroIcon component
  contentComponent: Component;     // Display component for stage content
  streamingStatuses: string[];     // Status values that show ellipsis
  colorScheme?: {                  // Optional custom colors
    background: string;
    border: string;
    text: string;
  };
}

/**
 * Stage Registry - Extensible configuration for all stage types
 * Adding new stages requires only adding entries here + creating content component
 */
export const STAGE_REGISTRY: Record<string, StageConfig> = {
  // === EXISTING STAGES ===
  planning_content: {
    type: 'planning_content',
    displayName: {
      streaming: 'Planning...',
      completed: 'Generated a plan'
    },
    icon: DocumentTextIcon,
    contentComponent: PlanningDisplay,
    streamingStatuses: ['streaming']
  },
  
  reasoning_chunk: {
    type: 'reasoning_chunk', 
    displayName: {
      streaming: 'Thinking...',
      completed: 'Thought for a few seconds'
    },
    icon: LightBulbIcon,
    contentComponent: ReasoningDisplay,
    streamingStatuses: ['streaming']
  },
  
  reflection_content: {
    type: 'reflection_content',
    displayName: {
      streaming: 'Reflecting...',
      completed: 'Reflection'
    },
    icon: MagnifyingGlassIcon,
    contentComponent: ReflectionDisplay,
    streamingStatuses: ['streaming_refinement']
  },
  
  // === FUTURE STAGES - NO FRONTEND CHANGES NEEDED ===
  knowledge_retrieval: {
    type: 'knowledge_retrieval',
    displayName: {
      streaming: 'Retrieving knowledge...',
      completed: 'Retrieved knowledge'
    },
    icon: CircleStackIcon,
    contentComponent: PlanningDisplay, // Placeholder - would need KnowledgeRetrievalDisplay component
    streamingStatuses: ['streaming', 'searching']
  },
  
  code_analysis: {
    type: 'code_analysis',
    displayName: {
      streaming: 'Analyzing code...',
      completed: 'Code analysis complete'
    },
    icon: CodeBracketIcon,
    contentComponent: PlanningDisplay, // Placeholder - would need CodeAnalysisDisplay component
    streamingStatuses: ['streaming', 'analyzing']
  }
  
  // ANY FUTURE STAGE CAN BE ADDED HERE...
};

/**
 * Get stage configuration by type
 */
export const getStageConfig = (stageType: string): StageConfig | null => {
  return STAGE_REGISTRY[stageType] || null;
};

/**
 * Check if stage is in streaming state
 */
export const isStreamingStage = (stageType: string, status?: string): boolean => {
  const config = getStageConfig(stageType);
  if (!config || !status) return false;
  return config.streamingStatuses.includes(status);
};

/**
 * Get appropriate stage display text based on status
 */
export const getStageDisplayText = (stageType: string, status?: string): string => {
  const config = getStageConfig(stageType);
  if (!config) return 'Unknown Stage';
  
  const isStreaming = isStreamingStage(stageType, status);
  return isStreaming ? config.displayName.streaming : config.displayName.completed;
};

/**
 * Get stage icon component
 */
export const getStageIcon = (stageType: string): Component => {
  const config = getStageConfig(stageType);
  return config?.icon || DocumentTextIcon;
};

/**
 * Get stage content component
 */
export const getStageContentComponent = (stageType: string): Component => {
  const config = getStageConfig(stageType);
  return config?.contentComponent || PlanningDisplay;
};

/**
 * Check if stage type is supported
 */
export const isSupportedStage = (stageType: string): boolean => {
  return stageType in STAGE_REGISTRY;
};

/**
 * Get all supported stage types
 */
export const getSupportedStageTypes = (): string[] => {
  return Object.keys(STAGE_REGISTRY);
}; 