import { ref, reactive, watchEffect } from 'vue';
// Import necessary types (Message, DisplayToolResponse, GroupedToolResponse, StreamChunk, etc.)
// Ensure these types are exported from useChatState.ts or a dedicated types file
import type { Message, DisplayToolResponse } from './useChatState';
import type { StreamChunk } from '@/types/api';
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
  SubAgentStepChunk,
  SubAgentFinalResponseChunk,
  ToolProgressChunk,
  ToolPhase,
  ToolProgressState
} from '@/types/api';
import { v4 as uuidv4 } from 'uuid'; // Import a UUID generator
import { safeJsonParse } from '@/utils/json';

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

export type TimelineResultEvent = { 
  type: 'result'; 
  id: string; 
  content: string; 
  status?: 'streaming' | 'completed';
  timestamp?: number; // Add timestamp for chronological ordering
};

export type TimelineArgumentsEvent = { 
  type: 'arguments'; 
  id: string; 
  arguments: any; 
  status?: 'streaming' | 'completed';
  timestamp?: number; // Add timestamp for chronological ordering
};

export type TimelineIntermediateResultEvent = { 
  type: 'intermediateResult'; 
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
  | TimelineResultEvent
  | TimelineArgumentsEvent
  | TimelineIntermediateResultEvent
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
  const subAgentFinalResponses: Record<string, string> = reactive({}); // Store final responses for tool results
  
  const generateTimelineItemId = (): string => {
    return `timeline_item_${uuidv4()}`; // Using uuid for better uniqueness
  };

  // --- REFACTORED: Generic handler for cognitive phase chunks ---
  const handleCognitivePhase = (
    timeline: { events: TimelineEvent[] },
    chunk: StreamChunk,
    phaseConfig: {
      startChunk: string,
      dataChunks: string[],
      resultChunk: string,
      endChunk: string,
      contentEventType: 'planning_content' | 'reasoning_chunk' | 'reflection_content',
    }
  ) => {
    const { dataChunks, resultChunk, endChunk, contentEventType } = phaseConfig;
    const chunkType = chunk.type;
    const timestamp = chunk.timestamp ? new Date(chunk.timestamp).getTime() : Date.now();

    // Handle Data Chunks (e.g., planning_data, thinking_data, reflection_critique_data)
    if (dataChunks.includes(chunkType)) {
      const data = (chunk as any).content;
      
      const lastEvent = timeline.events[timeline.events.length - 1];
      // Find the last event of the correct type that is still streaming
      const lastStreamingEvent = timeline.events
        .slice()
        .reverse()
        .find(e => e.type === contentEventType && e.status === 'streaming') as any;

      if (lastStreamingEvent) {
        lastStreamingEvent.content += data;
      } else {
        // If no streaming event is found, create a new one. This handles cases where a `start` chunk might be missed.
        timeline.events.push({
          type: contentEventType,
          id: generateTimelineItemId(),
          content: data,
          status: 'streaming',
          timestamp,
        } as any);
      }
    }
    // Handle Result Chunk
    else if (chunkType === resultChunk) {
      const result = (chunk as any).result;
      const contentEvent = timeline.events
        .slice()
        .reverse()
        .find(e => e.type === contentEventType && e.status === 'streaming') as any;

      if (contentEvent) {
        contentEvent.status = 'completed';
        const { parsed: parsedResult, error } = safeJsonParse(result);
        const finalRes = parsedResult ?? { isError: true, message: "Failed to parse result string.", originalContent: result };
        contentEvent.parsedResult = finalRes;
      }
    }
    // Handle End Chunk
    else if (chunkType === endChunk) {
      const lastStreamingEvent = timeline.events
        .slice()
        .reverse()
        .find(e => e.type === contentEventType && e.status === 'streaming') as any;
      if (lastStreamingEvent) {
        lastStreamingEvent.status = 'completed';
      }
    }
    // Handle Start Chunk
    else { // Assumes if not data, result, or end, it's the start chunk
        // Create an empty streaming content placeholder so the UI shows the block immediately
        timeline.events.push({
          type: contentEventType,
          id: generateTimelineItemId(),
          content: '',
          status: 'streaming',
          timestamp,
        } as any);
    }
  };

  // --- Logic Functions (Moved from ChatInterface) ---

  const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
    if (DEBUG_TOOL_STATE) console.log(`[SUB-AGENT] updateSubAgentContent`, {
      chunkType: chunk.type,
      agentName: chunk.agent_name,
      parentCallId: chunk.parent_call_id,
      toolCallId: chunk.tool_call_id,
      hasContent: !!(chunk as any).content,
      timestamp: chunk.timestamp
    });

    // Backend provides parent_call_id directly on the chunk object
    let parentToolCallId: string | undefined;
    
    if (chunk.parent_call_id) {
      parentToolCallId = chunk.parent_call_id;
    }

    // Fallback: Find parent tool call ID when not provided by backend
    // This handles cases where chunks are missing parent_call_id
    if (!parentToolCallId && chunk.agent_name && chunk.agent_name !== PRIMARY_AGENT_NAME) {
      const subAgentTool = message.toolResponses?.find(tr => 
        tr.name === chunk.agent_name && tr.status === 'processing'
      );
      if (subAgentTool && subAgentTool.tool_call_id) {
        parentToolCallId = subAgentTool.tool_call_id;
        DEBUG_TOOL_STATE && console.log(`[ToolState] Resolved parent tool call ID: ${parentToolCallId} for agent: ${chunk.agent_name}`);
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
      
      // Add arguments as the first timeline event for sub-agents
      if (chunk.type === 'tool_start') {
        const toolStartChunk = chunk as ToolStartChunk;
        if (toolStartChunk.execution_level === 'sub_agent' && toolStartChunk.arguments) {
          // Add arguments as a proper timeline event (like Arguments section but in timeline)
          timeline.events.push({
            type: 'arguments',
            id: generateTimelineItemId(),
            arguments: toolStartChunk.arguments,
            status: 'completed',
            timestamp: toolStartChunk.timestamp ? new Date(toolStartChunk.timestamp).getTime() : Date.now(),
          } as TimelineArgumentsEvent);
          
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added arguments as timeline event`);
        }
      }
      
      DEBUG_TOOL_STATE && console.log(`[ToolState SubAgent Timeline INIT for ${parentToolCallId}]`);
    }
    const timeline = subAgentTimelines[parentToolCallId];
    const chunkType = chunk.type;

    // --- Configuration for cognitive phase handlers ---
    const planningConfig = {
      startChunk: 'planning_start', dataChunks: ['planning_data'], resultChunk: 'planning_result', endChunk: 'planning_end',
      contentEventType: 'planning_content' as const,
    };
    const thinkingConfig = {
      startChunk: 'thinking_start', dataChunks: ['thinking_data'], resultChunk: 'thinking_result', endChunk: 'thinking_end',
      contentEventType: 'reasoning_chunk' as const,
    };
    const reflectionConfig = {
      startChunk: 'reflection_start', dataChunks: ['reflection_critique_data', 'reflection_refinement_data'], resultChunk: 'reflection_result', endChunk: 'reflection_end',
      contentEventType: 'reflection_content' as const,
    };

    const allPlanningChunks = [planningConfig.startChunk, ...planningConfig.dataChunks, planningConfig.resultChunk, planningConfig.endChunk];
    const allThinkingChunks = [thinkingConfig.startChunk, ...thinkingConfig.dataChunks, thinkingConfig.resultChunk, thinkingConfig.endChunk];
    const allReflectionChunks = [reflectionConfig.startChunk, ...reflectionConfig.dataChunks, reflectionConfig.resultChunk, reflectionConfig.endChunk];

    if (allPlanningChunks.includes(chunkType)) {
      handleCognitivePhase(timeline, chunk, planningConfig);
    } else if (allThinkingChunks.includes(chunkType)) {
      handleCognitivePhase(timeline, chunk, thinkingConfig);
    } else if (allReflectionChunks.includes(chunkType)) {
      handleCognitivePhase(timeline, chunk, reflectionConfig);
    } else {
      // Existing switch for other types (tool_start, tool_end, final_response etc.)
      switch (chunkType) {
        case 'content':
          const contentChunk = chunk as ContentChunk;
          if (contentChunk.content) {
              const contentTimestamp = contentChunk.timestamp ? new Date(contentChunk.timestamp).getTime() : Date.now();
              
              // First, check if there's an active cognitive phase streaming that this content should be part of
              const activeCognitivePhase = timeline.events
                .slice()
                .reverse()
                .find(e => 
                  (e.type === 'reasoning_chunk' || 
                   e.type === 'planning_content' || 
                   e.type === 'reflection_content') && 
                  (e as any).status === 'streaming'
                ) as any;
              
              if (activeCognitivePhase) {
                  // Append content to the active cognitive phase
                  activeCognitivePhase.content += contentChunk.content;
                  activeCognitivePhase.timestamp = contentTimestamp;
                  DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Appended content to active cognitive phase: ${activeCognitivePhase.type}`);
              } else {
                  // Sub-agent content = intermediate result (blue)
                  timeline.events.push({
                      id: generateTimelineItemId(),
                      type: 'intermediateResult',
                      content: contentChunk.content,
                      status: 'completed',
                      timestamp: contentTimestamp,
                  } as TimelineIntermediateResultEvent);
                  DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Created intermediate result event`);
              }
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
          }
          break;

        case 'sub_agent_final_response':
          // Sub-agent final response = final result (green)
          const finalData = chunk as SubAgentFinalResponseChunk;
          if (finalData.content) {
              timeline.events.push({
                  id: generateTimelineItemId(),
                  type: 'result',
                  content: finalData.content,
                  status: 'completed',
                  timestamp: finalData.timestamp ? new Date(finalData.timestamp).getTime() : Date.now(),
              } as TimelineResultEvent);
              DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Created final result event`);
              
              // Store simple completion for tool result (will be hidden by ToolDisplay)
              subAgentFinalResponses[parentToolCallId] = 'completed';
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
              
              // Complete any streaming events when sub-agent ends
              const streamingEvents = timeline.events.filter(e => 
                (e.type === 'thought' && (e as TimelineThoughtEvent).status === 'streaming') ||
                (e.type === 'result' && (e as TimelineResultEvent).status === 'streaming') ||
                (e.type === 'intermediateResult' && (e as TimelineIntermediateResultEvent).status === 'streaming') ||
                (e.type === 'reasoning_chunk' && (e as any).status === 'streaming') ||
                (e.type === 'planning_content' && (e as any).status === 'streaming') ||
                (e.type === 'reflection_content' && (e as any).status === 'streaming')
              );
              streamingEvents.forEach(event => {
                (event as any).status = 'completed';
              });
              
              DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Sub-agent completed, finalized ${streamingEvents.length} streaming events`);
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
          console.log(`🔍 [SUB-AGENT DEBUG] Unhandled chunk type: ${chunkType} for timeline: ${parentToolCallId}`);
          break;
      }
    }

    // Debug: Show current timeline state after processing
    if (DEBUG_TOOL_STATE) {
      console.log(`[Timeline ${parentToolCallId}] now has ${timeline.events.length} events`,
          timeline.events.map(e => ({ type: e.type, id: e.id, status: (e as any).status })));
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
        if (toolResponse.execution_context?.execution_level === 'sub_agent') {
          // Use the stored final response as the tool result for consistent formatting
          const finalResponse = subAgentFinalResponses[toolCallId];
          if (finalResponse) {
            parsedResultOrContent = finalResponse;
            DEBUG_TOOL_STATE && console.log(`[ToolState] Using stored final response for sub-agent ${toolResponse.name}`);
          } else {
            // Fallback to parsing tool_end result if no final response stored
            if (typeof toolEndChunk.result === 'string') {
              try {
                const subAgentCompletionData = JSON.parse(toolEndChunk.result);
                parsedResultOrContent = subAgentCompletionData;
              } catch (e) {
                parsedResultOrContent = toolEndChunk.result;
              }
            } else {
              parsedResultOrContent = toolEndChunk.result;
            }
            DEBUG_TOOL_STATE && console.warn(`[ToolState] No final response stored for sub-agent ${toolResponse.name}, using tool_end result`);
          }
          status = toolEndChunk.has_error ? 'error' : 'completed';
            
          // Mark the sub-agent's timeline as completed
          const subAgentTimeline = subAgentTimelines[toolCallId];
          if (subAgentTimeline) {
            subAgentTimeline.status = status;
            const lastSubAgentThought = subAgentTimeline.events[subAgentTimeline.events.length - 1];
            if (lastSubAgentThought && lastSubAgentThought.type === 'thought' && lastSubAgentThought.status === 'streaming') {
              lastSubAgentThought.status = 'completed';
            }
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
      clearReactiveObjectLocal(subAgentFinalResponses);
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
    subAgentFinalResponses,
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
