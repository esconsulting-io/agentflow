import { ref, reactive, type Ref, watchEffect } from 'vue';
// Import necessary types (Message, DisplayToolResponse, GroupedToolResponse, StreamChunk, etc.)
// Ensure these types are exported from useChatState.ts or a dedicated types file
import type { Message, DisplayToolResponse, GroupedToolResponse } from './useChatState';
import type { StreamChunk, ExecutionContext } from '@/types/api';
// Import all necessary specific chunk types
import type {
  ContentChunk,
  SubAgentContentChunk, // If you use this specific type
  PlannerContentChunk,
  ToolStartChunk,
  ToolEndChunk,
  ErrorChunk
  // Import other specific chunk types if they are relevant to this file's logic
} from '@/types/api';
import { v4 as uuidv4 } from 'uuid'; // Import a UUID generator

// Helper function (can be kept here or moved to a central util)
const getBufferKey = (executionId: string) => `buffer_${executionId}`;

// Define constants or import them if needed (e.g., PRIMARY_AGENT_NAME)
const PRIMARY_AGENT_NAME = "MasterAgent"; // Define locally or import
// const DEBUG = process.env.NODE_ENV !== 'production'; // Define locally or import
// Let's use a more controllable debug flag for tool state, defaulting to false
const DEBUG_TOOL_STATE = true; // Temporarily enable for detailed logs

// Define these types at the module level or import if shared
type TimelineThoughtEvent = { type: 'thought'; id: string; content: string; status?: 'streaming' | 'completed' };
type TimelineToolEvent = { type: 'tool'; id: string; data: DisplayToolResponse };
type TimelineEvent = TimelineThoughtEvent | TimelineToolEvent;

export function useToolStateAndLogic(messages: Ref<Message[]>) {

  // --- Tool Display State ---
  const expandedTools = ref<{ [key: string]: boolean }>({});
  const subAgentContentBuffer = reactive<Record<string, string>>({});
  const subAgentTimelines = reactive<Record<string, {
    events: Array<TimelineEvent>; // Changed from thought_messages and tool_calls
    status: 'in_progress' | 'completed' | 'error';
  }>>({});
  const orphanedTimelineAdditions = reactive<Record<string, string[]>>({});

  // --- DEFINE generateTimelineItemId HERE ---
  const generateTimelineItemId = (): string => {
    return `timeline_item_${uuidv4()}`; // Using uuid for better uniqueness
  };
  // --- END DEFINE ---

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
        events: [], // Initialize single events array
        status: 'in_progress',
      };
      DEBUG_TOOL_STATE && console.log(`[ToolState SubAgent Timeline INIT for ${parentToolCallId}]`);
    }
    const timeline = subAgentTimelines[parentToolCallId];
    const chunkType = chunk.type;
    const nestedToolContext = chunk.execution_context;

    const lastEvent = timeline.events[timeline.events.length - 1];
    if ((chunkType === 'tool_start' || chunkType === 'tool_end' || chunkType === 'error' || chunkType === 'error_chunk') && 
        lastEvent?.type === 'thought' && lastEvent.status === 'streaming') {
      lastEvent.status = 'completed';
    }

    if (chunkType === 'tool_start') {
      const toolStartChunk = chunk as ToolStartChunk;
      if (nestedToolContext?.agent_name === parentContextFromChunk?.tool_name && toolStartChunk.name) {
        const existingToolCall = timeline.events.find(ev => ev.type === 'tool' && ev.id === toolStartChunk.tool_call_id);
        if (!existingToolCall) {
          timeline.events.push({ // Push to single events array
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
          });
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added nested tool_start: ${toolStartChunk.name} (ID: ${toolStartChunk.tool_call_id})`);
        }
      }
    } else if (chunkType === 'tool_end') {
      const toolEndChunk = chunk as ToolEndChunk;
      if (toolEndChunk.tool_call_id === parentToolCallId && toolEndChunk.name === parentContextFromChunk?.tool_name) {
        timeline.status = toolEndChunk.has_error ? 'error' : 'completed';
        if (lastEvent?.type === 'thought' && lastEvent.status === 'streaming') {
          lastEvent.status = 'completed';
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Marked as ${timeline.status} (sub-agent itself ended).`);
      } else if (nestedToolContext?.agent_name === parentContextFromChunk?.tool_name) {
        const toolEvent = timeline.events.find(event => event.type === 'tool' && event.id === toolEndChunk.tool_call_id) as TimelineToolEvent | undefined;
        if (toolEvent) {
          toolEvent.data.status = toolEndChunk.has_error ? 'error' : 'completed';
          toolEvent.data.result = toolEndChunk.content;
          toolEvent.data.execution_context = nestedToolContext;
          DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Updated nested tool_end: ${toolEndChunk.name} (ID: ${toolEndChunk.tool_call_id}), Status: ${toolEvent.data.status}`);
        } else {
          DEBUG_TOOL_STATE && console.warn(`[Timeline: ${parentToolCallId}] No matching nested tool_start for tool_end: ${toolEndChunk.name} (ID: ${toolEndChunk.tool_call_id})`);
        }
      }
    } else if (chunkType === 'content') {
      const contentChunk = chunk as ContentChunk;
      if (nestedToolContext?.agent_name === parentContextFromChunk?.tool_name &&
          !nestedToolContext?.tool_name &&
          contentChunk.content && typeof contentChunk.content === 'string' && contentChunk.content.trim().length > 0) {
        
        const currentContent = contentChunk.content;
        const thoughtId = (nestedToolContext as any)?.message_id || (chunk as any)?.message_id || generateTimelineItemId();

        if (lastEvent?.type === 'thought' && lastEvent.status === 'streaming') {
          lastEvent.content += currentContent;
        } else {
          timeline.events.push({ // Push to single events array
            id: thoughtId,
            type: 'thought',
            content: currentContent,
            status: 'streaming',
          } as TimelineThoughtEvent);
        }
        DEBUG_TOOL_STATE && console.log(`[Timeline: ${parentToolCallId}] Added/Appended thought from ${nestedToolContext?.agent_name}. ID: ${thoughtId}`);
      }
    } else if (chunkType === 'error' || chunkType === 'error_chunk') {
      const errorChunk = chunk as ErrorChunk;
      if (errorChunk.tool_call_id === parentToolCallId && errorChunk.name === parentContextFromChunk?.tool_name) {
        timeline.status = 'error';
        DEBUG_TOOL_STATE && console.error(`[Timeline: ${parentToolCallId}] Marked as ERROR (sub-agent itself failed). Error:`, errorChunk.error);
      } else if (nestedToolContext?.agent_name === parentContextFromChunk?.tool_name) {
        const toolEvent = timeline.events.find(event => event.type === 'tool' && event.id === errorChunk.tool_call_id) as TimelineToolEvent | undefined;
        if (toolEvent) {
          toolEvent.data.status = 'error';
          toolEvent.data.result = errorChunk.error || { message: 'Unknown error in nested tool' };
          DEBUG_TOOL_STATE && console.error(`[Timeline: ${parentToolCallId}] Error in nested tool: ${errorChunk.name} (ID: ${errorChunk.tool_call_id}). Error:`, errorChunk.error);
        }
      }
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
