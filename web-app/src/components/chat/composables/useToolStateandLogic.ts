import { ref, reactive, type Ref, watchEffect } from 'vue';
// Import necessary types (Message, DisplayToolResponse, GroupedToolResponse, StreamChunk, etc.)
// Ensure these types are exported from useChatState.ts or a dedicated types file
import type { Message, DisplayToolResponse, GroupedToolResponse } from './useChatState';
import type { StreamChunk, ExecutionContext } from '@/types/api';
// Import all necessary specific chunk types
import type {
  ContentChunk,
  // SubAgentContentChunk, // If you use this specific type (can likely be removed if ContentChunk has is_refinement)
  // PlannerContentChunk, // Not directly used in this file's updateSubAgentContent
  ToolStartChunk,
  ToolEndChunk,
  ErrorChunk,
  ReasoningStartChunk,
  ReasoningChunkChunk,
  ReasoningEndChunk,
  ReflectionStartChunk,
  ReflectionStepChunk,
  ReflectionEndChunk,
  ContentRefinementStartChunk,
  ContentRefinementEndChunk,
  FinalAgentResponseTextChunk
} from '@/types/api';
import { v4 as uuidv4 } from 'uuid'; // Import a UUID generator

// Helper function (can be kept here or moved to a central util)
const getBufferKey = (executionId: string) => `buffer_${executionId}`;

// Define constants or import them if needed (e.g., PRIMARY_AGENT_NAME)
const PRIMARY_AGENT_NAME = "MasterAgent"; // Define locally or import
// const DEBUG = process.env.NODE_ENV !== 'production'; // Define locally or import
// Let's use a more controllable debug flag for tool state, defaulting to false
const DEBUG_TOOL_STATE = true; // Temporarily enable for detailed logs

// --- Timeline Event Type Definitions ---
export type TimelineThoughtEvent = { type: 'thought'; id: string; content: string; status?: 'streaming' | 'completed' };
export type TimelineToolEvent = { type: 'tool'; id: string; data: DisplayToolResponse };

// Reasoning Event Types for Timeline
export type TimelineReasoningStartEvent = { type: 'reasoning_start'; id: string; call_id?: string; };
export type TimelineReasoningContentEvent = { type: 'reasoning_chunk'; id: string; content: string; status?: 'streaming' | 'completed'; };
export type TimelineReasoningEndEvent = { type: 'reasoning_end'; id: string; call_id?: string; summary?: string; };

// Define TimelineReasoningEvent as a union of the specific reasoning events
// This specific union might not be needed if TimelineEvent covers all uses and is imported.
// However, if it's used internally or intended for more specific typing, it can remain.
export type TimelineReasoningEvent = TimelineReasoningStartEvent | TimelineReasoningEndEvent;

// Reflection and Refinement Event Types for Timeline
export type TimelineReflectionStartEvent = { type: 'reflection_start'; id: string; attempt?: number; max_attempts?: number; };
export type TimelineReflectionStepEvent = { type: 'reflection_step'; id: string; summary?: string; is_adequate?: boolean; }; // For assessment
export type TimelineRefinementStartEvent = { type: 'refinement_start'; id: string; };
export type TimelineRefinementContentEvent = { type: 'refinement_content'; id: string; content: string; is_refinement: boolean; status?: 'streaming_refinement' | 'completed_refinement'; };
export type TimelineRefinementEndEvent = { type: 'refinement_end'; id: string; };
export type TimelineReflectionEndEvent = { type: 'reflection_end'; id: string; status?: string; };

// Define TimelineReflectionEvent as a union of specific reflection and refinement lifecycle events
// Similar to TimelineReasoningEvent, review if this specific union export is necessary
// if TimelineEvent is the primary type used externally.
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
};

export type TimelineEvent = 
  | TimelineThoughtEvent 
  | TimelineToolEvent 
  | TimelineReasoningStartEvent
  | TimelineReasoningContentEvent
  | TimelineReasoningEndEvent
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

 
  const generateTimelineItemId = (): string => {
    return `timeline_item_${uuidv4()}`; // Using uuid for better uniqueness
  };

  // --- Logic Functions (Moved from ChatInterface) ---

  const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
    const parentContextFromChunk = chunk.parent_execution_context;
    const parentToolCallId = parentContextFromChunk?.tool_call_id;

    if (!parentToolCallId) {
      DEBUG_TOOL_STATE && console.warn('[ToolState] updateSubAgentContent: Missing parent_tool_call_id for chunk:', chunk.type, chunk);
      return;
    }

    if (!subAgentTimelines[parentToolCallId]) {
      subAgentTimelines[parentToolCallId] = {
        events: [],
        status: 'in_progress',
      };
      DEBUG_TOOL_STATE && console.log(`[ToolState SubAgent Timeline INIT for ${parentToolCallId}]`);
    }
    const timeline = subAgentTimelines[parentToolCallId];
    const chunkType = chunk.type;
    const nestedToolContext = chunk.execution_context;

    // Ensure last thought is completed if a new phase/tool starts
    const lastEvent = timeline.events[timeline.events.length - 1];
    if (chunkType !== 'reasoning_chunk' && chunkType !== 'content' /* for reflection content */ && 
        lastEvent?.type === 'thought' && lastEvent.status === 'streaming') {
        lastEvent.status = 'completed';
    }
     if (chunkType !== 'reasoning_chunk' && lastEvent?.type === 'reasoning_chunk' && (lastEvent as any).status === 'streaming') {
        (lastEvent as any).status = 'completed';
    }
    // Similar for reflection content if you make it a distinct event type

    switch (chunkType) {
      case 'reasoning_start':
        timeline.events.push({
          type: 'reasoning_start',
          id: generateTimelineItemId(),
          call_id: (chunk as ReasoningStartChunk).call_id,
        } as TimelineReasoningEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added reasoning_start`);
        break;

      case 'reasoning_chunk':
        const rChunk = chunk as ReasoningChunkChunk;
        const lastRsnEvent = timeline.events[timeline.events.length - 1];
        if (lastRsnEvent && lastRsnEvent.type === 'reasoning_chunk' && (lastRsnEvent as any).status === 'streaming') {
            (lastRsnEvent as TimelineReasoningContentEvent).content += rChunk.content;
        } else {
            timeline.events.push({
                type: 'reasoning_chunk',
                id: generateTimelineItemId(),
                content: rChunk.content,
                status: 'streaming' // Mark as streaming
            } as TimelineReasoningContentEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended reasoning_chunk`);
        break;

      case 'reasoning_end':
         const lastRsnEndEvent = timeline.events[timeline.events.length - 1];
         if (lastRsnEndEvent && lastRsnEndEvent.type === 'reasoning_chunk' && (lastRsnEndEvent as any).status === 'streaming') {
            (lastRsnEndEvent as any).status = 'completed'; // Mark previous chunk as completed
         }
        timeline.events.push({
          type: 'reasoning_end',
          id: generateTimelineItemId(),
          call_id: (chunk as ReasoningEndChunk).call_id,
          summary: (chunk as ReasoningEndChunk).reasoning_summary,
        } as TimelineReasoningEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added reasoning_end`);
        break;

      case 'reflection_start':
        const reflectStartChunk = chunk as ReflectionStartChunk;
        timeline.events.push({
            type: 'reflection_start',
            id: generateTimelineItemId(),
            attempt: reflectStartChunk.attempt,
            max_attempts: reflectStartChunk.max_attempts,
        } as TimelineReflectionEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added reflection_start`);
        break;

      case 'reflection_step':
        const reflectStepChunk = chunk as ReflectionStepChunk;
        timeline.events.push({
            type: 'reflection_step', // You might want a more specific event type like 'reflection_assessment'
            id: generateTimelineItemId(),
            summary: reflectStepChunk.summary,
            is_adequate: reflectStepChunk.is_adequate,
        } as TimelineReflectionEvent); // Adapt TimelineReflectionEvent if needed
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added reflection_step`);
        break;
      
      case 'content_refinement_start':
        timeline.events.push({ type: 'refinement_start', id: generateTimelineItemId()} as TimelineReflectionEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added content_refinement_start`);
        break;

      case 'content': // This now also needs to handle refined content for sub-agents
        const contentChunk = chunk as ContentChunk;
        if (nestedToolContext?.agent_name === parentContextFromChunk?.tool_name &&
            !nestedToolContext?.tool_name && // Ensure it's primary content of sub-agent
            contentChunk.content && typeof contentChunk.content === 'string' && contentChunk.content.trim().length > 0) {
            
            const isRefinement = (contentChunk as any).is_refinement === true; // Check for refinement flag
            const lastEv = timeline.events[timeline.events.length - 1];

            // If it's refinement content, or if the last event was a refinement_start
            if (isRefinement || (lastEv && lastEv.type === 'refinement_start')) {
                 if (lastEv && (lastEv.type === 'reflection_content' || lastEv.type === 'refinement_start') && (lastEv as any).status === 'streaming_refinement') {
                    (lastEv as TimelineReflectionContentEvent).content += contentChunk.content;
                 } else {
                    if (lastEv && (lastEv.type === 'refinement_start')) (lastEv as any).status = 'ended_to_make_way_for_content'; // Mark old start
                    timeline.events.push({
                        id: generateTimelineItemId(),
                        type: 'reflection_content', // Or a new type like 'refinement_content_chunk'
                        content: contentChunk.content,
                        is_refinement: true,
                        status: 'streaming_refinement' // Add a status for ongoing refinement content
                    } as TimelineReflectionContentEvent);
                 }
            } else { // Standard sub-agent "thought" content
                if (lastEv && lastEv.type === 'thought' && lastEv.status === 'streaming') {
                    lastEv.content += contentChunk.content;
                } else {
                    timeline.events.push({
                        id: generateTimelineItemId(),
                        type: 'thought',
                        content: contentChunk.content,
                        status: 'streaming',
                    } as TimelineThoughtEvent);
                }
            }
            DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended sub-agent content (isRefinement: ${isRefinement})`);
        }
        break;
        
      case 'content_refinement_end':
        const lastRefContentEvent = timeline.events[timeline.events.length - 1];
        if (lastRefContentEvent && (lastRefContentEvent.type === 'reflection_content' || lastRefContentEvent.type === 'refinement_start') && (lastRefContentEvent as any).status === 'streaming_refinement') {
            (lastRefContentEvent as any).status = 'completed_refinement';
        }
        timeline.events.push({ type: 'refinement_end', id: generateTimelineItemId() } as TimelineReflectionEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added content_refinement_end`);
        break;

      case 'reflection_end':
        const reflectEndChunk = chunk as ReflectionEndChunk;
        timeline.events.push({
            type: 'reflection_end',
            id: generateTimelineItemId(),
            status: reflectEndChunk.status,
        } as TimelineReflectionEvent);
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added reflection_end`);
        break;
      
      // Existing tool_start, tool_end, error handling for nested tools
      case 'tool_start':
        const toolStartChunk = chunk as ToolStartChunk;
        if (nestedToolContext?.agent_name === parentContextFromChunk?.tool_name && toolStartChunk.name) {
            const existingToolCall = timeline.events.find(ev => ev.type === 'tool' && ev.id === toolStartChunk.tool_call_id);
            if (!existingToolCall) {
              timeline.events.push({
                type: 'tool',
                id: toolStartChunk.tool_call_id,
                data: {
                  tool_call_id: toolStartChunk.tool_call_id,
                  name: toolStartChunk.name,
                  arguments: toolStartChunk.arguments,
                  status: 'processing',
                  result: null,
                  icon: toolStartChunk.icon,
                  execution_context: nestedToolContext,
                  call_id: nestedToolContext?.execution_id || toolStartChunk.tool_call_id,
                  parent_tool_call_id: parentToolCallId, // The sub-agent's invocation ID
                  retryCount: 0,
                  nestedToolResponses: [],
                } as DisplayToolResponse,
              } as TimelineToolEvent);
              DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added nested tool_start: ${toolStartChunk.name} (ID: ${toolStartChunk.tool_call_id})`);
            }
        }
        break;
      case 'tool_end':
        const toolEndChunk = chunk as ToolEndChunk;
        if (toolEndChunk.tool_call_id === parentToolCallId && toolEndChunk.name === parentContextFromChunk?.tool_name) {
            timeline.status = toolEndChunk.has_error ? 'error' : 'completed';
             const lastThoughtEv = timeline.events[timeline.events.length -1];
             if(lastThoughtEv?.type === 'thought' && lastThoughtEv.status === 'streaming') lastThoughtEv.status = 'completed';
             if(lastThoughtEv?.type === 'reasoning_chunk' && (lastThoughtEv as any).status === 'streaming') (lastThoughtEv as any).status = 'completed';
            DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Sub-agent call itself ended. Status: ${timeline.status}`);
        } else {
            // update nested tool
            const toolEvent = timeline.events.find(event => event.type === 'tool' && event.id === toolEndChunk.tool_call_id) as TimelineToolEvent | undefined;
            if (toolEvent) {
                toolEvent.data.status = toolEndChunk.has_error ? 'error' : 'completed';
                toolEvent.data.result = toolEndChunk.content;
            }
        }
        break;
      case 'error':
      case 'error_chunk':
        const errorChunk = chunk as ErrorChunk;
        if (errorChunk.tool_call_id === parentToolCallId) { // Error for the sub-agent tool itself
            timeline.status = 'error';
        } else { // Error for a nested tool
            const toolEvent = timeline.events.find(event => event.type === 'tool' && event.id === errorChunk.tool_call_id) as TimelineToolEvent | undefined;
            if (toolEvent) {
                toolEvent.data.status = 'error';
                toolEvent.data.result = errorChunk.error || { message: 'Unknown error in nested tool' };
            }
        }
        break;
      
      case 'final_agent_response_text': // Sub-agent's own final response text
        // This signals the end of the sub-agent's primary output for *this specific turn* of the sub-agent.
        // The ConversationManager on the backend will use this for history.
        // On the frontend, we've already been building up content for the timeline.
        // We just need to ensure any "streaming" status on the last thought/content event is marked completed.
        const lastTimelineEvent = timeline.events[timeline.events.length - 1];
        if (lastTimelineEvent) {
            if ((lastTimelineEvent.type === 'thought' || lastTimelineEvent.type === 'reflection_content' || lastTimelineEvent.type === 'reasoning_chunk') && (lastTimelineEvent as any).status?.startsWith('streaming')) {
                 (lastTimelineEvent as any).status = (lastTimelineEvent as any).status.replace('streaming', 'completed');
            }
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Received final_agent_response_text from sub-agent.`);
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
      toolNameFromChunk = toolEndChunk.name;
    } else if (chunk.type === 'error' || chunk.type === 'error_chunk') {
      const errorChunk = chunk as ErrorChunk;
      toolCallId = errorChunk.tool_call_id; 
      toolNameFromChunk = errorChunk.name;
    } else {
      return; 
    }

    if (!message.toolResponses || !toolCallId) {
      if (!toolCallId && (chunk.type === 'error' || chunk.type === 'error_chunk')) {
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
        parsedResultOrContent = toolEndChunk.content; // Start with raw content

        // Handle sub-agent completion specifically
        if (toolResponse.execution_context?.callable_type === 'sub_agent' && typeof toolEndChunk.content === 'string') {
          try {
            const subAgentCompletionData = JSON.parse(toolEndChunk.content);
            if (subAgentCompletionData && subAgentCompletionData.type === 'sub_agent_stream_completed') {
              // Use the actual sub_agent_output as the result for display
              parsedResultOrContent = subAgentCompletionData.sub_agent_output || `Sub-agent ${toolResponse.name} finished.`;
              status = subAgentCompletionData.status === 'error' || toolEndChunk.has_error ? 'error' : 'completed';
              
              // Mark the sub-agent's timeline and its last thought as completed
              const subAgentTimeline = subAgentTimelines[toolCallId];
              if (subAgentTimeline) {
                subAgentTimeline.status = status;
                const lastSubAgentThought = subAgentTimeline.events[subAgentTimeline.events.length - 1];
                if (lastSubAgentThought && lastSubAgentThought.type === 'thought' && lastSubAgentThought.status === 'streaming') {
                  // If the last thought's content is identical to the sub_agent_output,
                  // we can mark it as completed and rely on the main result.
                  // Otherwise, it might be an earlier distinct thought.
                  if (lastSubAgentThought.content.trim() === (subAgentCompletionData.sub_agent_output || "").trim()) {
                     lastSubAgentThought.status = 'completed';
                     // Optionally, remove this last thought if it's purely redundant with the final output
                     // This depends on whether you want to show the "final output" as a distinct thought or only in the result.
                     // For now, just mark as completed.
                  }
                }
              }
            } else {
              // If it's a sub-agent but not the specific completion structure, parse normally if possible
              try {
                 parsedResultOrContent = JSON.parse(toolEndChunk.content);
              } catch(e) { /* use raw content if not JSON */ }
            }
          } catch (e) {
            // Content was not JSON or not the expected structure, use raw content for sub-agent if not handled above
            DEBUG_TOOL_STATE && console.warn(`[ToolState] Sub-agent ${toolResponse.name} (ID: ${toolCallId}) content not standard JSON completion, using raw/semi-parsed.`);
          }
        } else if (typeof toolEndChunk.content === 'string') { // For regular tools
          try {
            parsedResultOrContent = JSON.parse(toolEndChunk.content);
            if (typeof parsedResultOrContent === 'object' && parsedResultOrContent !== null && parsedResultOrContent.error) {
              status = 'error';
              parsedResultOrContent = parsedResultOrContent.error; 
            }
          } catch (e) {
            // Not JSON, use raw content
          }
        }
        
        if (toolEndChunk.has_error) status = 'error'; // Explicit error flag from chunk overrides

      } else if (chunk.type === 'error' || chunk.type === 'error_chunk') {
        const errorChunk = chunk as ErrorChunk; 
        parsedResultOrContent = errorChunk.error || { message: "Unknown error occurred" };
        status = 'error';
        DEBUG_TOOL_STATE && console.warn(`[ToolState] Explicit error for tool ${toolResponse.name || toolNameFromChunk} (ID: ${toolCallId})`, parsedResultOrContent);
      }
      
      toolResponse.result = parsedResultOrContent;
      toolResponse.status = status;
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

    const placeholderId = toolStartChunk.tool_call_id;
    const toolName = toolStartChunk.name;
    const toolArguments = toolStartChunk.arguments || {};
    const icon = toolStartChunk.icon || null;

    const context = toolStartChunk.execution_context;
    const executionId = context?.execution_id;

    if (!placeholderId || !toolName || !context || !executionId) {
      DEBUG_TOOL_STATE && console.warn("[ToolState] addToolCallPlaceholder: Missing required IDs from tool_start chunk", chunk.type, chunk.name);
      return;
    }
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
      execution_context: context,
      retryCount: 0,
      nestedToolResponses: [],
      icon: icon,
    });

    message.toolResponses.push(newPlaceholder);
    DEBUG_TOOL_STATE && console.log(`[ToolState] Added placeholder ${placeholderId} ('${toolName}') to main list with icon: ${icon}`);

    if (context.callable_type === 'sub_agent') {
      const timelineKey = placeholderId;
      if (!subAgentTimelines[timelineKey]) {
        subAgentTimelines[timelineKey] = {
          events: [],
          status: 'in_progress',
        };
        DEBUG_TOOL_STATE && console.log(`[ToolState] Initialized timeline for top-level sub-agent ${toolName} (Timeline Key: ${timelineKey})`);
        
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

    // For tool calls within a sub-agent
    if (chunk.type === 'tool_start' && chunk.name) {
      const toolCallId = chunk.tool_call_id;
      const subAgentContext = chunk.execution_context;
      
      // Only process nested tool calls if they belong to a sub-agent
      if (subAgentContext?.agent_name && 
          subAgentContext.agent_name !== PRIMARY_AGENT_NAME && 
          subAgentContext.callable_type === 'tool') {
          
        // Find parent sub-agent's timeline
        const parentTimelineKey = subAgentContext?.master_invoking_tool_call_id || 
                                 subAgentContext?.parent_tool_call_id;
                                 
        if (parentTimelineKey && subAgentTimelines[parentTimelineKey]) {
          // Add to nested timeline for this sub-agent
          subAgentTimelines[parentTimelineKey].events.push({
            type: 'tool',
            id: `tool_${toolCallId}`,
            data: {
              tool_call_id: toolCallId,
              name: chunk.name,
              arguments: chunk.arguments,
              status: 'processing',
              result: null
            }
          } as TimelineToolEvent);
        }
      }
    }
  };

  const toggleToolResult = (callId: string) => {
    expandedTools.value[callId] = !expandedTools.value[callId];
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
    addToolCallPlaceholder,
    toggleToolResult,
    clearToolState,
    getBufferKey,
    generateTimelineItemId
  };
}
