import { ref, reactive, type Ref, watchEffect } from 'vue';
// Import necessary types (Message, DisplayToolResponse, GroupedToolResponse, StreamChunk, etc.)
// Ensure these types are exported from useChatState.ts or a dedicated types file
import type { Message, DisplayToolResponse, GroupedToolResponse } from './useChatState';
import type { StreamChunk, ExecutionContext } from '@/types/api';
// Import all necessary specific chunk types that actually exist
import type {
  ContentChunk,
  ToolStartChunk,
  ToolEndChunk,
  ErrorChunk,
  PlanningStartChunk,
  PlanningDataChunk,
  PlanningResultChunk,
  PlanningEndChunk,
  ThinkingStartChunk,
  ThinkingDataChunk,
  ThinkingResultChunk,
  ThinkingEndChunk,
  ReflectionStartChunk,
  ReflectionCritiqueDataChunk,
  ReflectionRefinementDataChunk,
  ReflectionResultChunk,
  ReflectionEndChunk,
  SubAgentStartChunk,
  SubAgentStepChunk,
  SubAgentEndChunk,
  SubAgentFinalResponseChunk,
  ToolProgressChunk,
  ToolPhase,
  ToolProgressState
} from '@/types/api';
import { v4 as uuidv4 } from 'uuid'; // Import a UUID generator

// Helper function (can be kept here or moved to a central util)
const getBufferKey = (executionId: string) => `buffer_${executionId}`;

// Define constants or import them if needed (e.g., PRIMARY_AGENT_NAME)
const PRIMARY_AGENT_NAME = "MasterAgent"; // Define locally or import
// const DEBUG = process.env.NODE_ENV !== 'production'; // Define locally or import
// Let's use a more controllable debug flag for tool state, defaulting to false
const DEBUG_TOOL_STATE = false; // Disabled to reduce console noise for debugging

// --- Re-import or define Result types similar to useChatState for clarity here ---
// These should ideally be imported from a shared types definition if they exactly match
// For now, defining them here to ensure the structure for parsedResult is clear.
export interface PlanResult {
  requires_plan: boolean;
  thoughts: string;
  plan_steps: string[] | Array<{ description: string; [key: string]: any }>; // Allow array of strings or objects for plan_steps
  error?: string | null;
}

export interface ThinkingResult {
  thoughts: string; // Base thinking result
  summary?: string;
  key_insights?: string[];
  reasoning_steps?: Array<{ step: string; rationale?: string; evidence?: string[] }>;
  error?: string | null;
}

export interface ReflectionResult {
  is_adequate: boolean;
  critique?: string | null;
  refined_response?: string | null;
  error?: string | null;
  // Add other fields from FRONTEND_SPECIFICATION if needed, like quality_score, improvements
  improvements?: string[];
  quality_score?: number;
  refinement_reasoning?: string;
}

export interface CognitivePhaseError {
  isError: true; // Discriminator
  message: string;
  originalContent?: string | null; // Allow null in addition to undefined and string
}

// --- Timeline Event Type Definitions ---
export type TimelineThoughtEvent = { 
  type: 'thought'; 
  id: string; 
  content: string; 
  status?: 'streaming' | 'completed';
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineToolEvent = { 
  type: 'tool'; 
  id: string; 
  data: DisplayToolResponse;
  timestamp?: number; // Add timestamp for chronological ordering
};

// Reasoning Event Types for Timeline (using actual backend types)
export type TimelineReasoningStartEvent = { 
  type: 'reasoning_start'; 
  id: string; 
  call_id?: string;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineReasoningContentEvent = { 
  type: 'reasoning_chunk'; 
  id: string; 
  content: string; 
  status?: 'streaming' | 'completed'; 
  parsedResult?: ThinkingResult | CognitivePhaseError;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineReasoningEndEvent = { 
  type: 'reasoning_end'; 
  id: string; 
  call_id?: string; 
  summary?: string;
  timestamp?: number; // Add timestamp for chronological ordering
};

// Define TimelineReasoningEvent as a union of the specific reasoning events
export type TimelineReasoningEvent = TimelineReasoningStartEvent | TimelineReasoningEndEvent;

// Planning Event Types for Timeline (NEW - more logical!)
export type TimelinePlanningStartEvent = { 
  type: 'planning_start'; 
  id: string; 
  call_id?: string;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelinePlanningContentEvent = { 
  type: 'planning_content'; 
  id: string; 
  content: string; 
  status?: 'streaming' | 'completed'; 
  parsedResult?: PlanResult | CognitivePhaseError;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelinePlanningEndEvent = { 
  type: 'planning_end'; 
  id: string; 
  call_id?: string; 
  summary?: string;
  timestamp?: number; // Add timestamp for chronological ordering
};

// Define TimelinePlanningEvent as a union of the specific planning events
export type TimelinePlanningEvent = TimelinePlanningStartEvent | TimelinePlanningEndEvent;

// Reflection and Refinement Event Types for Timeline
export type TimelineReflectionStartEvent = { 
  type: 'reflection_start'; 
  id: string; 
  attempt?: number; 
  max_attempts?: number;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineReflectionStepEvent = { 
  type: 'reflection_step'; 
  id: string; 
  summary?: string; 
  is_adequate?: boolean;
  timestamp?: number; // Add timestamp for chronological ordering
}; 
export type TimelineRefinementStartEvent = { 
  type: 'refinement_start'; 
  id: string;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineRefinementContentEvent = { 
  type: 'refinement_content'; 
  id: string; 
  content: string; 
  is_refinement: boolean; 
  status?: 'streaming_refinement' | 'completed_refinement';
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineRefinementEndEvent = { 
  type: 'refinement_end'; 
  id: string;
  timestamp?: number; // Add timestamp for chronological ordering
};
export type TimelineReflectionEndEvent = { 
  type: 'reflection_end'; 
  id: string; 
  status?: string;
  timestamp?: number; // Add timestamp for chronological ordering
};

// Define TimelineReflectionEvent as a union of specific reflection and refinement lifecycle events
export type TimelineReflectionEvent = 
  | TimelineReflectionStartEvent 
  | TimelineReflectionStepEvent 
  | TimelineRefinementStartEvent 
  | TimelineRefinementEndEvent 
  | TimelineReflectionEndEvent;

// Add the new type definition here
// Export this type
export type TimelineReflectionContentEvent = {
  type: 'reflection_content';
  id: string;
  content: string;
  is_refinement: boolean;
  status?: 'streaming_refinement' | 'completed_refinement';
  parsedResult?: ReflectionResult | CognitivePhaseError;
  timestamp?: number; // Add timestamp for chronological ordering
};

export type TimelineEvent = 
  | TimelineThoughtEvent 
  | TimelineToolEvent 
  | TimelineReasoningStartEvent
  | TimelineReasoningContentEvent
  | TimelineReasoningEndEvent
  | TimelinePlanningStartEvent
  | TimelinePlanningContentEvent
  | TimelinePlanningEndEvent
  | TimelineReflectionStartEvent
  | TimelineReflectionStepEvent
  | TimelineReflectionContentEvent
  | TimelineRefinementStartEvent
  | TimelineRefinementContentEvent
  | TimelineRefinementEndEvent
  | TimelineReflectionEndEvent;

export function useToolStateAndLogic() {

  // --- Tool Display State ---
  const expandedTools = ref<{ [key: string]: boolean }>({});
  const subAgentContentBuffer = reactive<Record<string, string>>({});
  const subAgentTimelines = reactive<Record<string, {
    events: Array<TimelineEvent>; // Changed from thought_messages and tool_calls
    status: 'in_progress' | 'completed' | 'error';
  }>>({});
  const orphanedTimelineAdditions = reactive<Record<string, string[]>>({});
  
  // Add chunk deduplication tracking
  const processedChunkIds = reactive<Set<string>>(new Set());

  const generateTimelineItemId = (): string => {
    return `timeline_item_${uuidv4()}`; // Using uuid for better uniqueness
  };

  // --- Logic Functions (Moved from ChatInterface) ---

  const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
    // Backend provides parent_call_id directly on the chunk object
    let parentToolCallId: string | undefined;
    
    if (chunk.parent_call_id) {
      parentToolCallId = chunk.parent_call_id;
    }

    // FIXME: Backend issue - SalesforceAgent chunks don't have parent_call_id set properly
    // For now, we need to find the parent tool call ID by looking at active tool calls
    if (!parentToolCallId && chunk.agent_name && chunk.agent_name !== PRIMARY_AGENT_NAME) {
      // Find the tool call for this sub-agent by looking at toolResponses
      const subAgentTool = message.toolResponses?.find(tr => 
        tr.name === chunk.agent_name && tr.status === 'processing'
      );
      if (subAgentTool && subAgentTool.tool_call_id) {
        parentToolCallId = subAgentTool.tool_call_id;
        DEBUG_TOOL_STATE && console.log(`[ToolState] Found parent tool call ID: ${parentToolCallId} for agent: ${chunk.agent_name}`);
      }
    }

    if (!parentToolCallId) {
      DEBUG_TOOL_STATE && console.warn('[ToolState] updateSubAgentContent: Missing parent_call_id for chunk:', chunk.type, chunk);
      return;
    }

    if (!subAgentTimelines[parentToolCallId]) {
      subAgentTimelines[parentToolCallId] = {
        events: [],
        status: 'in_progress',
      };
      
      const timeline = subAgentTimelines[parentToolCallId];
      
      // Add the master agent's request as the first timeline event for sub-agents
      if (chunk.type === 'tool_start') {
        const toolStartChunk = chunk as ToolStartChunk;
        if (toolStartChunk.execution_level === 'sub_agent' && toolStartChunk.arguments) {
          // Extract the message and additional_context from tool arguments
          const toolArgs = toolStartChunk.arguments as any;
          const requestMessage = toolArgs?.message || 'No message provided';
          const additionalContext = toolArgs?.additional_context;
          
          let requestContent = `**Request:** ${requestMessage}`;
          if (additionalContext) {
            requestContent += `\n\n**Additional Context:** ${additionalContext}`;
          }
          
          timeline.events.push({
            type: 'thought',
            id: generateTimelineItemId(),
            content: requestContent,
            status: 'completed',
            timestamp: toolStartChunk.timestamp ? new Date(toolStartChunk.timestamp).getTime() : Date.now(),
          } as TimelineThoughtEvent);
          
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added master agent request`);
        }
      }
      
      DEBUG_TOOL_STATE && console.log(`[ToolState SubAgent Timeline INIT for ${parentToolCallId}]`);
    }
    const timeline = subAgentTimelines[parentToolCallId];
    const chunkType = chunk.type;

    // Ensure last thought is completed if a new phase/tool starts
    const lastEvent = timeline.events[timeline.events.length - 1];
    if (chunkType !== 'thinking_data' && chunkType !== 'planning_data' && chunkType !== 'content' /* for reflection content */ && 
        lastEvent?.type === 'thought' && lastEvent.status === 'streaming') {
        lastEvent.status = 'completed';
    }
     if (chunkType !== 'thinking_data' && lastEvent && lastEvent.type === 'reasoning_chunk' && lastEvent.status === 'streaming') {
        lastEvent.status = 'completed';
    }
     if (chunkType !== 'planning_data' && lastEvent && lastEvent.type === 'planning_content' && lastEvent.status === 'streaming') {
        lastEvent.status = 'completed';
    }
    // Similar for reflection content if you make it a distinct event type

    switch (chunkType) {
      case 'planning_start':
        const planningTimestamp = chunk.timestamp ? new Date(chunk.timestamp).getTime() : Date.now();
        timeline.events.push({
          type: 'planning_start',
          id: generateTimelineItemId(),
          call_id: (chunk as PlanningStartChunk).call_id,
          timestamp: planningTimestamp,
        } as TimelinePlanningEvent);

        // Create an empty streaming planning_content placeholder so the UI shows the block immediately
        const lastPlanEvt = timeline.events[timeline.events.length - 1];
        if (!lastPlanEvt || lastPlanEvt.type !== 'planning_content') {
          timeline.events.push({
            type: 'planning_content',
            id: generateTimelineItemId(),
            content: '',
            status: 'streaming',
            timestamp: planningTimestamp,
          } as TimelinePlanningContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added planning_start`);
        break;

      case 'thinking_start':
        const thinkingTimestamp = chunk.timestamp ? new Date(chunk.timestamp).getTime() : Date.now();
        timeline.events.push({
          type: 'reasoning_start',
          id: generateTimelineItemId(),
          call_id: (chunk as ThinkingStartChunk).call_id,
          timestamp: thinkingTimestamp,
        } as TimelineReasoningEvent);

        // Create an empty streaming reasoning_chunk placeholder so the UI shows the block immediately
        const lastEvt = timeline.events[timeline.events.length - 1];
        if (!lastEvt || lastEvt.type !== 'reasoning_chunk') {
          timeline.events.push({
            type: 'reasoning_chunk',
            id: generateTimelineItemId(),
            content: '',
            status: 'streaming',
            timestamp: thinkingTimestamp,
          } as TimelineReasoningContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added thinking_start`);
        break;

      case 'planning_data':
        const pChunk = chunk as PlanningDataChunk;
        const lastPlanningEvent = timeline.events[timeline.events.length - 1];
        if (lastPlanningEvent && lastPlanningEvent.type === 'planning_content' && (lastPlanningEvent as any).status === 'streaming') {
            // Append to existing streaming planning chunk
            (lastPlanningEvent as TimelinePlanningContentEvent).content += pChunk.content;
        } else {
            // Create new planning chunk
            timeline.events.push({
                type: 'planning_content',
                id: generateTimelineItemId(),
                content: pChunk.content,
                status: 'streaming', // Mark as streaming
                timestamp: pChunk.timestamp ? new Date(pChunk.timestamp).getTime() : Date.now(),
            } as TimelinePlanningContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended planning_data`);
        break;

      case 'thinking_data':
        const tChunk = chunk as ThinkingDataChunk;
        const lastReasoningEvent = timeline.events[timeline.events.length - 1];
        if (lastReasoningEvent && lastReasoningEvent.type === 'reasoning_chunk' && (lastReasoningEvent as any).status === 'streaming') {
            // Append to existing streaming reasoning chunk
            (lastReasoningEvent as TimelineReasoningContentEvent).content += tChunk.content;
        } else {
            // Create new reasoning chunk
            timeline.events.push({
                type: 'reasoning_chunk',
                id: generateTimelineItemId(),
                content: tChunk.content,
                status: 'streaming', // Mark as streaming
                timestamp: tChunk.timestamp ? new Date(tChunk.timestamp).getTime() : Date.now(),
            } as TimelineReasoningContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended thinking_data`);
        break;

      case 'thinking_end':
         const lastRsnEndEvent = timeline.events[timeline.events.length - 1];
         if (lastRsnEndEvent && lastRsnEndEvent.type === 'reasoning_chunk' && lastRsnEndEvent.status === 'streaming') {
            lastRsnEndEvent.status = 'completed'; // Mark previous chunk as completed
         }
        timeline.events.push({
          type: 'reasoning_end',
          id: generateTimelineItemId(),
          call_id: (chunk as ThinkingEndChunk).call_id,
          summary: "Thinking completed",
          timestamp: chunk.timestamp ? new Date(chunk.timestamp).getTime() : Date.now(),
        } as TimelineReasoningEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added thinking_end`);
        break;

      case 'reflection_start':
        const reflectStartChunk = chunk as ReflectionStartChunk;
        const reflectionStartTimestamp = reflectStartChunk.timestamp ? new Date(reflectStartChunk.timestamp).getTime() : Date.now();
        timeline.events.push({
            type: 'reflection_start',
            id: generateTimelineItemId(),
            timestamp: reflectionStartTimestamp,
        } as TimelineReflectionEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added reflection_start`);
        break;

      case 'reflection_critique_data':
        const reflectCritiqueChunk = chunk as ReflectionCritiqueDataChunk;
        const lastReflectionEvent = timeline.events[timeline.events.length - 1];
        if (lastReflectionEvent && lastReflectionEvent.type === 'reflection_content' && lastReflectionEvent.status === 'streaming_refinement') {
            lastReflectionEvent.content += reflectCritiqueChunk.content;
        } else {
            // Create new reflection content event using backend timestamp
            timeline.events.push({
                id: generateTimelineItemId(),
                type: 'reflection_content',
                content: reflectCritiqueChunk.content,
                is_refinement: false,
                status: 'streaming_refinement',
                timestamp: reflectCritiqueChunk.timestamp ? new Date(reflectCritiqueChunk.timestamp).getTime() : Date.now(),
            } as TimelineReflectionContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended reflection_critique_data`);
        break;
      
      case 'reflection_refinement_data':
        const refineChunk = chunk as ReflectionRefinementDataChunk;
        const lastRefEvent = timeline.events[timeline.events.length - 1];
        if (lastRefEvent && lastRefEvent.type === 'reflection_content' && lastRefEvent.status === 'streaming_refinement') {
            lastRefEvent.content += refineChunk.content;
        } else {
            timeline.events.push({
                id: generateTimelineItemId(),
                type: 'reflection_content',
                content: refineChunk.content,
                is_refinement: true,
                status: 'streaming_refinement',
                timestamp: refineChunk.timestamp ? new Date(refineChunk.timestamp).getTime() : Date.now(),
            } as TimelineReflectionContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended reflection_refinement_data`);
        break;

      case 'reflection_result':
        const reflectResultChunk = chunk as ReflectionResultChunk;
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Received reflection_result`, reflectResultChunk.result);
        // Find the last TimelineReflectionContentEvent to update it with the parsed result
        const lastReflectContentEvent = timeline.events
          .slice()
          .reverse()
          .find(e => e.type === 'reflection_content') as TimelineReflectionContentEvent | undefined;

        if (lastReflectContentEvent) {
          let processedResult: ReflectionResult | CognitivePhaseError;
          const rawResult = reflectResultChunk.result;

          if (typeof rawResult === 'string') {
            try {
              processedResult = JSON.parse(rawResult) as ReflectionResult;
            } catch (e) {
              console.error(`[Timeline: ${parentToolCallId}] Failed to parse reflection_result string:`, e, rawResult);
              processedResult = { isError: true, message: "Failed to parse result string.", originalContent: rawResult };
            }
          } else {
            // If not a string, assume it's already a ReflectionResult object or compatible
            processedResult = rawResult as ReflectionResult;
          }
          lastReflectContentEvent.parsedResult = processedResult;
          lastReflectContentEvent.status = 'completed_refinement'; // Mark as completed
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Updated reflection_content with parsedResult`, lastReflectContentEvent);
        } else {
          // This case should ideally not happen if reflection_start and reflection_critique_data were processed correctly.
          // However, as a fallback, create a new event just for the result.
          let fallbackParsedResult: ReflectionResult | CognitivePhaseError;
          const rawFallbackResult = reflectResultChunk.result;
          if (typeof rawFallbackResult === 'string') {
            try {
              fallbackParsedResult = JSON.parse(rawFallbackResult) as ReflectionResult;
            } catch (e) {
              DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Failed to parse reflection_result string for fallback event:`, e, rawFallbackResult);
              fallbackParsedResult = { isError: true, message: "Failed to parse result string (fallback).", originalContent: rawFallbackResult };
            }
          } else {
            fallbackParsedResult = rawFallbackResult as ReflectionResult;
          }
          timeline.events.push({
            type: 'reflection_content', // Use existing type, but it will only have parsedResult
            id: generateTimelineItemId(),
            content: '', // No accumulated content as we missed data chunks
            is_refinement: false, // Default
            parsedResult: fallbackParsedResult,
            status: 'completed_refinement',
            timestamp: reflectResultChunk.timestamp ? new Date(reflectResultChunk.timestamp).getTime() : Date.now(),
          } as TimelineReflectionContentEvent);
          DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Added reflection_result as a new event because no prior reflection_content was found.`);
        }
        break;

      case 'content':
        const contentChunk = chunk as ContentChunk;
        if (contentChunk.content) {
            const contentTimestamp = contentChunk.timestamp ? new Date(contentChunk.timestamp).getTime() : Date.now();
            
            // Check if we should add this as a new response or append to existing
            const lastEvent = timeline.events[timeline.events.length - 1];
            
            // If last event is a streaming thought, append content
            if (lastEvent && lastEvent.type === 'thought' && lastEvent.status === 'streaming') {
                lastEvent.content += contentChunk.content;
                // Update timestamp to the latest content timestamp
                lastEvent.timestamp = contentTimestamp;
                DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Appended content to streaming thought`);
            } else {
                // Create new thought/response event
                timeline.events.push({
                    id: generateTimelineItemId(),
                    type: 'thought',
                    content: contentChunk.content,
                    status: 'streaming',
                    timestamp: contentTimestamp,
                } as TimelineThoughtEvent);
                DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added new content as thought`);
            }
        }
        break;

      case 'planning_result':
        const planResultChunk = chunk as PlanningResultChunk;
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Received planning_result`, planResultChunk.result);
        const lastPlanContentEvent = timeline.events
          .slice()
          .reverse()
          .find(e => e.type === 'planning_content') as TimelinePlanningContentEvent | undefined;

        if (lastPlanContentEvent) {
          let processedResult: PlanResult | CognitivePhaseError;
          const rawResult = planResultChunk.result;

          if (typeof rawResult === 'string') {
            try {
              processedResult = JSON.parse(rawResult) as PlanResult;
            } catch (e) {
              console.error(`[Timeline: ${parentToolCallId}] Failed to parse planning_result string:`, e, rawResult);
              processedResult = { isError: true, message: "Failed to parse result string.", originalContent: rawResult };
            }
          } else {
            processedResult = rawResult as PlanResult;
          }
          lastPlanContentEvent.parsedResult = processedResult;
          lastPlanContentEvent.status = 'completed';
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Updated planning_content with parsedResult`, lastPlanContentEvent);
        } else {
          let fallbackParsedResult: PlanResult | CognitivePhaseError;
          const rawFallbackResult = planResultChunk.result;
          if (typeof rawFallbackResult === 'string') {
            try {
              fallbackParsedResult = JSON.parse(rawFallbackResult) as PlanResult;
            } catch (e) {
              DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Failed to parse planning_result string for fallback event:`, e, rawFallbackResult);
              fallbackParsedResult = { isError: true, message: "Failed to parse result string (fallback).", originalContent: rawFallbackResult };
            }
          } else {
            fallbackParsedResult = rawFallbackResult as PlanResult;
          }
          timeline.events.push({
            type: 'planning_content',
            id: generateTimelineItemId(),
            content: '',
            parsedResult: fallbackParsedResult,
            status: 'completed',
            timestamp: planResultChunk.timestamp ? new Date(planResultChunk.timestamp).getTime() : Date.now(),
          } as TimelinePlanningContentEvent);
          DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Added planning_result as a new event because no prior planning_content was found.`);
        }
        break;

      case 'planning_end':
         const lastPlanningEndEvent = timeline.events[timeline.events.length - 1];
         if (lastPlanningEndEvent && lastPlanningEndEvent.type === 'planning_content' && lastPlanningEndEvent.status === 'streaming') {
            lastPlanningEndEvent.status = 'completed';
         }
        timeline.events.push({
          type: 'planning_end', // Use proper planning end type!
          id: generateTimelineItemId(),
          call_id: (chunk as PlanningEndChunk).call_id,
          summary: "Planning completed",
          timestamp: chunk.timestamp ? new Date(chunk.timestamp).getTime() : Date.now(),
        } as TimelinePlanningEndEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added planning_end`);
        break;

      case 'thinking_result':
        const thinkingResultChunk = chunk as ThinkingResultChunk;
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Received thinking_result`, thinkingResultChunk.result);
        const lastThinkingContentEvent = timeline.events
          .slice()
          .reverse()
          .find(e => e.type === 'reasoning_chunk') as TimelineReasoningContentEvent | undefined;

        if (lastThinkingContentEvent) {
          let processedResult: ThinkingResult | CognitivePhaseError;
          const rawResult = thinkingResultChunk.result;

          if (typeof rawResult === 'string') {
            try {
              processedResult = JSON.parse(rawResult) as ThinkingResult;
            } catch (e) {
              console.error(`[Timeline: ${parentToolCallId}] Failed to parse thinking_result string:`, e, rawResult);
              processedResult = { isError: true, message: "Failed to parse result string.", originalContent: rawResult };
            }
          } else {
            processedResult = rawResult as ThinkingResult;
          }
          lastThinkingContentEvent.parsedResult = processedResult;
          lastThinkingContentEvent.status = 'completed'; 
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Updated reasoning_chunk with parsedResult`, lastThinkingContentEvent);
        } else {
          let fallbackParsedResult: ThinkingResult | CognitivePhaseError;
          const rawFallbackResult = thinkingResultChunk.result;
          if (typeof rawFallbackResult === 'string') {
            try {
              fallbackParsedResult = JSON.parse(rawFallbackResult) as ThinkingResult;
            } catch (e) {
              DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Failed to parse thinking_result string for fallback event:`, e, rawFallbackResult);
              fallbackParsedResult = { isError: true, message: "Failed to parse result string (fallback).", originalContent: rawFallbackResult };
            }
          } else {
            fallbackParsedResult = rawFallbackResult as ThinkingResult;
          }
          timeline.events.push({
            type: 'reasoning_chunk',
            id: generateTimelineItemId(),
            content: '',
            parsedResult: fallbackParsedResult,
            status: 'completed',
            timestamp: thinkingResultChunk.timestamp ? new Date(thinkingResultChunk.timestamp).getTime() : Date.now(),
          } as TimelineReasoningContentEvent);
          DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Added thinking_result as a new event because no prior reasoning_chunk was found.`);
        }
        break;

      // Sub-agent response lifecycle handlers
      case 'sub_agent_start':
        // Mark the beginning of sub-agent response generation
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Sub-agent response generation started`);
        break;

      case 'sub_agent_step':
        // Sub-agent step content
        const stepData = chunk as SubAgentStepChunk;
        if (stepData.content) {
            timeline.events.push({
                id: generateTimelineItemId(),
                type: 'thought',
                content: stepData.content,
                status: 'completed',
                timestamp: stepData.timestamp ? new Date(stepData.timestamp).getTime() : Date.now(),
            } as TimelineThoughtEvent);
            DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added sub-agent step`);
        }
        break;

      case 'sub_agent_final_response':
        // Sub-agent's truly final response
        const finalData = chunk as SubAgentFinalResponseChunk;
        if (finalData.content) {
            // Update the last thought or add final response
            const lastEvent = timeline.events[timeline.events.length - 1];
            if (lastEvent && lastEvent.type === 'thought' && 
                (lastEvent.status === 'streaming' || lastEvent.status === 'completed')) {
                // Check if the content is significantly different to avoid unnecessary updates
                const existingContent = lastEvent.content.trim();
                const newContent = finalData.content.trim();
                
                // If the new content is substantially the same as existing, just ensure it's marked completed
                if (existingContent === newContent || newContent.includes(existingContent) || existingContent.includes(newContent)) {
                    lastEvent.status = 'completed';
                    DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Updated existing thought status to completed (content similar)`);
                } else {
                    // Content is significantly different, update the thought content
                    lastEvent.content = finalData.content;
                    lastEvent.status = 'completed';
                    DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Updated last thought with final content`);
                }
            } else {
                // No recent thought event, add a new one
                timeline.events.push({
                    id: generateTimelineItemId(),
                    type: 'thought',
                    content: finalData.content,
                    status: 'completed',
                    timestamp: finalData.timestamp ? new Date(finalData.timestamp).getTime() : Date.now(),
                } as TimelineThoughtEvent);
                DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added new final response thought`);
            }
        }
        break;
      
      // Existing tool_start, tool_end, error handling for nested tools
      case 'tool_start':
        const toolStartChunk = chunk as ToolStartChunk;
        if (toolStartChunk.tool_name) {
            const existingToolCall = timeline.events.find(ev => ev.type === 'tool' && ev.id === toolStartChunk.tool_call_id);
            if (!existingToolCall) {
              const toolTimestamp = toolStartChunk.timestamp ? new Date(toolStartChunk.timestamp).getTime() : Date.now();
              timeline.events.push({
                type: 'tool',
                id: toolStartChunk.tool_call_id,
                timestamp: toolTimestamp,
                data: {
                  tool_call_id: toolStartChunk.tool_call_id,
                  name: toolStartChunk.tool_name,
                  arguments: toolStartChunk.arguments,
                  status: 'processing',
                  result: null,
                  icon: toolStartChunk.icon,
                  execution_context: {
                    conversation_id: toolStartChunk.conversation_id,
                    message_id: toolStartChunk.message_id,
                    call_id: toolStartChunk.call_id,
                    agent_name: toolStartChunk.agent_name,
                    parent_call_id: toolStartChunk.parent_call_id,
                    tool_name: toolStartChunk.tool_name,
                    tool_call_id: toolStartChunk.tool_call_id,
                    execution_level: toolStartChunk.execution_level,
                    run_id: toolStartChunk.call_id,
                    timestamp_start: toolTimestamp,
                  },
                  call_id: toolStartChunk.call_id,
                  parent_tool_call_id: parentToolCallId, // The sub-agent's invocation ID
                  retryCount: 0,
                  nestedToolResponses: [],
                } as DisplayToolResponse,
              } as TimelineToolEvent);
              DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added nested tool_start: ${toolStartChunk.tool_name} (ID: ${toolStartChunk.tool_call_id})`);
            }
        }
        break;
        
      case 'tool_end':
        const toolEndChunk = chunk as ToolEndChunk;
        console.log('[DEBUG] Tool end chunk received:', {
          tool_call_id: toolEndChunk.tool_call_id,
          tool_name: toolEndChunk.tool_name,
          result: toolEndChunk.result,
          has_error: toolEndChunk.has_error
        });
        
        if (toolEndChunk.tool_call_id === parentToolCallId && toolEndChunk.tool_name) {
            timeline.status = toolEndChunk.has_error ? 'error' : 'completed';
             const lastThoughtEv = timeline.events[timeline.events.length -1];
             if(lastThoughtEv && lastThoughtEv.type === 'thought' && lastThoughtEv.status === 'streaming') lastThoughtEv.status = 'completed';
             if(lastThoughtEv && lastThoughtEv.type === 'reasoning_chunk' && lastThoughtEv.status === 'streaming') lastThoughtEv.status = 'completed';
            DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Sub-agent call itself ended. Status: ${timeline.status}`);
        } else {
            // update nested tool
            const toolEvent = timeline.events.find(event => event.type === 'tool' && event.id === toolEndChunk.tool_call_id) as TimelineToolEvent | undefined;
            if (toolEvent) {
                toolEvent.data.status = toolEndChunk.has_error ? 'error' : 'completed';
                
                // Consistent result parsing for nested tools
                let parsedNestedResult = toolEndChunk.result;
                if (typeof toolEndChunk.result === 'string') {
                    try {
                        parsedNestedResult = JSON.parse(toolEndChunk.result);
                    } catch (e) {
                        // If parsing fails, keep the original string result
                        DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Failed to parse nested tool result string for ${toolEndChunk.tool_name}:`, e, toolEndChunk.result);
                    }
                }
                toolEvent.data.result = parsedNestedResult;
                toolEvent.data.timestamp_end = toolEndChunk.timestamp ? new Date(toolEndChunk.timestamp).getTime() : Date.now();
            }
        }
        break;
        
      case 'error':
        const errorChunk = chunk as ErrorChunk;
        if (errorChunk.tool_call_id === parentToolCallId) { // Error for the sub-agent tool itself
            timeline.status = 'error';
        } else { // Error for a nested tool
            const toolEvent = timeline.events.find(event => event.type === 'tool' && event.id === errorChunk.tool_call_id) as TimelineToolEvent | undefined;
            if (toolEvent) {
                toolEvent.data.status = 'error';
                toolEvent.data.result = errorChunk.error || { message: 'Unknown error in nested tool' };
                toolEvent.data.timestamp_end = errorChunk.timestamp ? new Date(errorChunk.timestamp).getTime() : Date.now();
            }
        }
        break;

      default:
        DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] Unhandled chunk type in updateSubAgentContent: ${chunkType}`);
    }
  };

  const updateToolResponse = (message: Message, chunk: StreamChunk) => {
    let toolCallId: string | null | undefined = null;
    let toolNameFromChunk: string | null | undefined = null;

    if (chunk.type === 'tool_end') {
      const toolEndChunk = chunk as ToolEndChunk;
      toolCallId = toolEndChunk.tool_call_id;
      toolNameFromChunk = toolEndChunk.tool_name;
    } else if (chunk.type === 'error') {
      const errorChunk = chunk as ErrorChunk;
      toolCallId = errorChunk.tool_call_id; 
      toolNameFromChunk = errorChunk.tool_name;
    } else {
      return; 
    }

    if (!message.toolResponses || !toolCallId) {
      if (!toolCallId && (chunk.type === 'error')) {
        DEBUG_TOOL_STATE && console.warn(`[ToolState] updateToolResponse: Received '${chunk.type}' without a tool_call_id.`);
      }
      return;
    }

    const toolResponse = message.toolResponses.find(tr => tr.tool_call_id === toolCallId);

    if (toolResponse) {
      let parsedResultOrContent: any; // Can be string or object
      let status: 'completed' | 'error' = toolResponse.status === 'error' ? 'error' : 'completed'; // Preserve existing error status

      if (chunk.type === 'tool_end') {
        const toolEndChunk = chunk as ToolEndChunk;
        console.log('[DEBUG] Tool end chunk received:', {
          tool_call_id: toolEndChunk.tool_call_id,
          tool_name: toolEndChunk.tool_name,
          result: toolEndChunk.result,
          has_error: toolEndChunk.has_error
        });
        
        // Handle sub-agent completion specifically
        if (toolResponse.execution_context?.execution_level === 'sub_agent' && typeof toolEndChunk.result === 'string') {
          try {
            // Try to parse the result as JSON
            const subAgentCompletionData = JSON.parse(toolEndChunk.result);
            if (subAgentCompletionData && subAgentCompletionData.type === 'sub_agent_stream_completed') {
              // For sub-agent completion, show a simple status message to avoid duplication with final response
              parsedResultOrContent = `completed`;
              status = subAgentCompletionData.status === 'error' || toolEndChunk.has_error ? 'error' : 'completed';
            } else {
              // Check if this looks like a raw tool result (like Salesforce query)
              if (subAgentCompletionData && 
                  subAgentCompletionData.records && 
                  Array.isArray(subAgentCompletionData.records) &&
                  typeof subAgentCompletionData.totalSize === 'number') {
                // For Salesforce-like results, show a simple completion message
                // The detailed result will be in the sub-agent's final response
                parsedResultOrContent = `Retrieved ${subAgentCompletionData.totalSize} record${subAgentCompletionData.totalSize !== 1 ? 's' : ''}`;
              } else {
                // For other structured data, use the result but keep it concise
                parsedResultOrContent = subAgentCompletionData;
              }
              status = toolEndChunk.has_error ? 'error' : 'completed';
            }
            
            // Mark the sub-agent's timeline as completed
            const subAgentTimeline = subAgentTimelines[toolCallId];
            if (subAgentTimeline) {
              subAgentTimeline.status = status;
              const lastSubAgentThought = subAgentTimeline.events[subAgentTimeline.events.length - 1];
              if (lastSubAgentThought && lastSubAgentThought.type === 'thought' && lastSubAgentThought.status === 'streaming') {
                lastSubAgentThought.status = 'completed';
              }
            }
          } catch (e) {
            // Content was not JSON or parsing failed, use raw content for sub-agent
            parsedResultOrContent = toolEndChunk.result;
            status = toolEndChunk.has_error ? 'error' : 'completed';
            DEBUG_TOOL_STATE && console.warn(`[ToolState] Sub-agent ${toolResponse.name} (ID: ${toolCallId}) result parsing failed, using raw content.`, e);
          }
        } else if (typeof toolEndChunk.result === 'string') { // For regular tools
          try {
            parsedResultOrContent = JSON.parse(toolEndChunk.result);
            if (typeof parsedResultOrContent === 'object' && parsedResultOrContent !== null && parsedResultOrContent.error) {
              status = 'error';
              parsedResultOrContent = parsedResultOrContent.error; 
            }
          } catch (e) {
            // Not JSON, use raw result
          }
        }
        
        if (toolEndChunk.has_error) status = 'error'; // Explicit error flag from chunk overrides

      } else if (chunk.type === 'error') {
        const errorChunk = chunk as ErrorChunk; 
        parsedResultOrContent = errorChunk.error || { message: "Unknown error occurred" };
        status = 'error';
        DEBUG_TOOL_STATE && console.warn(`[ToolState] Explicit error for tool ${toolResponse.name || toolNameFromChunk} (ID: ${toolCallId})`, parsedResultOrContent);
      }
      
      toolResponse.result = parsedResultOrContent;
      toolResponse.status = status;
      toolResponse.timestamp_end = chunk.timestamp ? new Date(chunk.timestamp).getTime() : Date.now();
      // DEBUG_TOOL_STATE && console.log(`[ToolState] Updated tool ${toolResponse.name} (ID: ${toolCallId}) status: ${status}`);
    } else {
      DEBUG_TOOL_STATE && console.warn(`[ToolState] updateToolResponse: Could not find toolResponse for tool_call_id: ${toolCallId}`);
    }
  };

  const addToolCallPlaceholder = (message: Message, chunk: StreamChunk) => {
    if (chunk.type !== 'tool_start') {
      return;
    }
    const toolStartChunk = chunk as ToolStartChunk;

    if (!message.toolResponses) {
      message.toolResponses = [];
    }

    // Extract IDs directly from chunk - backend sends these fields directly
    const placeholderId = toolStartChunk.tool_call_id;
    const toolName = toolStartChunk.tool_name;
    const toolArguments = toolStartChunk.arguments || {};
    const icon = toolStartChunk.icon || null;

    // Get execution context data directly from chunk since it's flat
    const executionId = toolStartChunk.call_id || placeholderId;

    if (!placeholderId || !toolName) {
      DEBUG_TOOL_STATE && console.warn("[ToolState] addToolCallPlaceholder: Missing required IDs from tool_start chunk", chunk.type, toolName, "tool_call_id:", placeholderId);
      return;
    }

    // Check if this tool call already exists
    if (message.toolResponses.some(tr => tr.tool_call_id === placeholderId)) {
      return;
    }

    const newPlaceholder: DisplayToolResponse = reactive({
      name: toolName,
      tool_call_id: placeholderId,
      execution_id: executionId,
      call_id: executionId,
      arguments: toolArguments,
      result: 'Processing...',
      status: 'processing',
      execution_context: {
        conversation_id: toolStartChunk.conversation_id,
        message_id: toolStartChunk.message_id,
        run_id: toolStartChunk.call_id,
        call_id: toolStartChunk.call_id,
        agent_name: toolStartChunk.agent_name,
        parent_call_id: toolStartChunk.parent_call_id,
        tool_name: toolStartChunk.tool_name,
        tool_call_id: toolStartChunk.tool_call_id,
        execution_level: toolStartChunk.execution_level,
        timestamp_start: toolStartChunk.timestamp ? new Date(toolStartChunk.timestamp).getTime() : Date.now(),
      },
      retryCount: 0,
      nestedToolResponses: [],
      icon: icon,
    });

    message.toolResponses.push(newPlaceholder);
    DEBUG_TOOL_STATE && console.log(`[ToolState] Added placeholder ${placeholderId} ('${toolName}') to main list with icon: ${icon}`);

    // Handle sub-agent timeline initialization
    if (toolStartChunk.execution_level === 'sub_agent') {
      const timelineKey = placeholderId;
      if (!subAgentTimelines[timelineKey]) {
        subAgentTimelines[timelineKey] = {
          events: [],
          status: 'in_progress',
        };
        DEBUG_TOOL_STATE && console.log(`[ToolState] Initialized timeline for top-level sub-agent ${toolName} (Timeline Key: ${timelineKey})`);
        
        // Process any orphaned timeline additions
        if (orphanedTimelineAdditions[executionId]) {
          DEBUG_TOOL_STATE && console.log(`[ToolState] Processing ${orphanedTimelineAdditions[executionId].length} orphaned children for parent ${toolName} (Timeline Key: ${timelineKey}, Exec ID: ${executionId})`);
          orphanedTimelineAdditions[executionId].forEach(orphanToolCallId => {
            const orphanPlaceholder = message.toolResponses?.find(tr => tr.tool_call_id === orphanToolCallId);
            if (orphanPlaceholder) {
              if (!subAgentTimelines[timelineKey].events.find(item => item.id === orphanToolCallId)) {
                subAgentTimelines[timelineKey].events.push({ type: 'tool', id: orphanToolCallId, data: orphanPlaceholder });
                DEBUG_TOOL_STATE && console.log(`[ToolState] Added buffered nested tool ${orphanToolCallId} to timeline ${timelineKey}`);
              }
            } else {
              DEBUG_TOOL_STATE && console.error(`[ToolState] Could not find placeholder for buffered orphan ID ${orphanToolCallId}`);
            }
          });
          delete orphanedTimelineAdditions[executionId];
        }

        // Process any buffered content for this sub-agent
        const bufferKey = getBufferKey(executionId);
        if (subAgentContentBuffer[bufferKey]) {
            const bufferedContent = subAgentContentBuffer[bufferKey];
            subAgentTimelines[timelineKey].events.push({
                id: generateTimelineItemId(),
                type: 'thought',
                content: bufferedContent,
                status: 'streaming',
            } as TimelineThoughtEvent);
            delete subAgentContentBuffer[bufferKey];
            DEBUG_TOOL_STATE && console.log(`[ToolState] Processed buffered content for sub-agent ${toolName} using buffer key ${bufferKey}`);
        }
      }
    }

    // Handle nested tool calls within sub-agents
    if (chunk.type === 'tool_start' && toolStartChunk.tool_name) {
      const toolCallId = toolStartChunk.tool_call_id;
      const subAgentContext = toolStartChunk;
      
      // Only process nested tool calls if they belong to a sub-agent
      if (subAgentContext?.agent_name && 
          subAgentContext.agent_name !== PRIMARY_AGENT_NAME && 
          subAgentContext.execution_level === 'standard_tool') {
          
        // Find parent sub-agent's timeline
        const parentTimelineKey = subAgentContext?.parent_call_id;
                                 
        if (parentTimelineKey && subAgentTimelines[parentTimelineKey]) {
          // Add to nested timeline for this sub-agent
          subAgentTimelines[parentTimelineKey].events.push({
            type: 'tool',
            id: `tool_${toolCallId}`,
            data: {
              tool_call_id: toolCallId,
              name: toolStartChunk.tool_name,
              arguments: toolStartChunk.arguments,
              status: 'processing',
              result: null,
              timestamp_start: toolStartChunk.timestamp ? new Date(toolStartChunk.timestamp).getTime() : Date.now(),
            }
          } as TimelineToolEvent);
        }
      }
    }
  };

  const toggleToolResult = (callId: string) => {
    expandedTools.value[callId] = !expandedTools.value[callId];
  };

  const updateToolProgress = (message: Message, chunk: StreamChunk) => {
    if (chunk.type !== 'tool_progress') {
      return;
    }

    const progressChunk = chunk as ToolProgressChunk;
    const toolCallId = progressChunk.tool_call_id;

    if (!toolCallId || !message.toolResponses) {
      DEBUG_TOOL_STATE && console.warn('[ToolState] updateToolProgress: Missing tool_call_id or toolResponses');
      return;
    }

    // Find the tool response to update
    const toolResponse = message.toolResponses.find((tr: any) => tr.tool_call_id === toolCallId);
    if (!toolResponse) {
      DEBUG_TOOL_STATE && console.warn(`[ToolState] updateToolProgress: Tool response not found for tool_call_id: ${toolCallId}`);
      return;
    }

    // Extract progress data from agent_metadata
    const progressData = progressChunk.agent_metadata;
    const phase = progressData.phase;
    const phaseName = progressData.phase_name;
    const status = progressData.status;
    const message_text = progressChunk.content;
    const metadata = progressData.progress_metadata;

    // Initialize progress state if it doesn't exist
    if (!(toolResponse as any).progress) {
      (toolResponse as any).progress = reactive({
        tool_call_id: toolCallId,
        tool_name: toolResponse.name,
        phases: [],
        is_expanded: false,
        last_updated: Date.now()
      }) as ToolProgressState;
    }

    const progressState = (toolResponse as any).progress as ToolProgressState;
    
    // Find existing phase or create new one
    let existingPhase = progressState.phases.find((p: ToolPhase) => p.phase === phase);
    
    if (existingPhase) {
      // Update existing phase
      existingPhase.status = status;
      existingPhase.message = message_text;
      existingPhase.timestamp = Date.now();
      
      // Merge metadata
      Object.assign(existingPhase.metadata, metadata);
      
      // Add duration if completed
      if (status === 'completed' && metadata.duration_ms) {
        existingPhase.duration_ms = metadata.duration_ms;
      }
      
      DEBUG_TOOL_STATE && console.log(`[ToolState] Updated progress phase: ${phase} (${status}) for tool: ${toolResponse.name}`);
    } else {
      // Create new phase
      const newPhase: ToolPhase = {
        phase: phase,
        phase_name: phaseName,
        status: status,
        message: message_text,
        timestamp: Date.now(),
        metadata: { ...metadata },
        visual: String(status) === 'completed' ? 'success' : String(status) === 'failed' ? 'error' : 'active'
      };
      
      if (status === 'completed' && metadata.duration_ms) {
        newPhase.duration_ms = metadata.duration_ms;
      }
      
      progressState.phases.push(newPhase);
      DEBUG_TOOL_STATE && console.log(`[ToolState] Added new progress phase: ${phase} (${status}) for tool: ${toolResponse.name}`);
    }

    // Update current phase and last updated timestamp
    if (String(status) === 'started' || String(status) === 'active') {
      progressState.current_phase = phase;
    } else if (String(status) === 'completed' || String(status) === 'failed') {
      // Clear current phase if this was the active one
      if (progressState.current_phase === phase) {
        progressState.current_phase = undefined;
      }
    }
    
    progressState.last_updated = Date.now();

    // Auto-expand progress on first phase start
    if (progressState.phases.length === 1 && String(status) === 'started') {
      progressState.is_expanded = false;
    }
  };

  const clearToolState = () => {
      const clearReactiveObjectLocal = (obj: Record<string, any>) => {
          for (const key in obj) {
              if (Object.prototype.hasOwnProperty.call(obj, key)) {
                  delete obj[key];
              }
          }
      };
      clearReactiveObjectLocal(expandedTools.value);
      clearReactiveObjectLocal(subAgentContentBuffer);
      clearReactiveObjectLocal(subAgentTimelines);
      clearReactiveObjectLocal(orphanedTimelineAdditions);
  };

  // Move watchEffect inside the composable function
  watchEffect(() => {
    console.log('[useToolStateAndLogic] subAgentTimelines updated:', JSON.parse(JSON.stringify(subAgentTimelines)));
  });

  // --- Return state and functions ---
  return {
    expandedTools,
    subAgentContentBuffer,
    subAgentTimelines,
    updateSubAgentContent,
    updateToolResponse,
    updateToolProgress,
    addToolCallPlaceholder,
    toggleToolResult,
    clearToolState,
    getBufferKey,
    generateTimelineItemId
  };
}
