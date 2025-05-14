import { ref, reactive, type Ref } from 'vue';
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

// Helper function (can be kept here or moved to a central util)
const getBufferKey = (executionId: string) => `buffer_${executionId}`;

// Define constants or import them if needed (e.g., PRIMARY_AGENT_NAME)
const PRIMARY_AGENT_NAME = "MasterAgent"; // Define locally or import
const DEBUG = process.env.NODE_ENV !== 'production'; // Define locally or import

export function useToolStateAndLogic(messages: Ref<Message[]>) { // Accept messages ref as argument

  // --- Tool Display State ---
  const expandedTools = ref<{ [key: string]: boolean }>({});
  const subAgentContentBuffer = reactive<Record<string, string>>({});
  const subAgentTimelines = reactive<Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>>>({});
  const orphanedTimelineAdditions = reactive<Record<string, string[]>>({});

  // --- Logic Functions (Moved from ChatInterface) ---

  const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
    // This function expects chunks carrying textual content for a sub-agent.
    if (chunk.type !== 'content' && chunk.type !== 'sub_agent_content' && chunk.type !== 'planner_content_chunk') {
      // console.warn("updateSubAgentContent: Received unsuitable chunk type:", chunk.type);
      return;
    }

    // After this check, TypeScript knows chunk is one of the above, which should have 'content'.
    // Explicitly cast if necessary for clarity or if union is too broad for TS to infer directly.
    const contentCarryingChunk = chunk as ContentChunk | SubAgentContentChunk | PlannerContentChunk;
    
    const context = contentCarryingChunk.execution_context;
    const parentExecutionId = context?.parent_execution_id;
    const content = contentCarryingChunk.content; // Now safe to access

    if (!parentExecutionId || typeof content !== 'string' || !context) {
      console.warn("updateSubAgentContent missing data, content is not a string, or no context", chunk);
      return;
    }

    const parentToolResponse = message.toolResponses?.find(tr =>
      tr.execution_id === parentExecutionId && tr.execution_context?.callable_type === 'sub_agent'
    );
    const parentTimelineKey = parentToolResponse?.tool_call_id;

    if (!parentTimelineKey) {
      const bufferKey = getBufferKey(parentExecutionId);
      if (!subAgentContentBuffer[bufferKey]) subAgentContentBuffer[bufferKey] = "";
      subAgentContentBuffer[bufferKey] += content;
      return;
    }

    if (!subAgentTimelines[parentTimelineKey]) {
      subAgentTimelines[parentTimelineKey] = [];
      const bufferKey = getBufferKey(parentExecutionId);
      if (subAgentContentBuffer[bufferKey]) {
        const bufferedContent = subAgentContentBuffer[bufferKey];
        const thoughtBlockId = `${parentTimelineKey}_thought_buffered_${Date.now()}`;
        subAgentTimelines[parentTimelineKey].push({
          type: 'thought', data: { content: bufferedContent }, id: thoughtBlockId
        });
        delete subAgentContentBuffer[bufferKey];
      }
    }

    const timeline = subAgentTimelines[parentTimelineKey];
    const lastEvent = timeline.length > 0 ? timeline[timeline.length - 1] : null;

    if (lastEvent && lastEvent.type === 'thought') {
      lastEvent.data.content += content;
    } else {
      if (content.trim()) {
        const thoughtBlockId = `${parentTimelineKey}_thought_${Date.now()}_${Math.random().toString(36).substring(2, 7)}`;
        timeline.push({ type: 'thought', data: { content: content }, id: thoughtBlockId });
      }
    }
  };

  const updateToolResponse = (message: Message, chunk: StreamChunk) => {
    let toolCallId: string | null | undefined = null;
    let toolNameFromChunk: string | null | undefined = null; // For error reporting

    // This function handles final results or errors for tools.
    // It primarily expects 'tool_end' or 'error_chunk'/'error' types that are tool-related.
    if (chunk.type === 'tool_end') {
      const toolEndChunk = chunk as ToolEndChunk;
      toolCallId = toolEndChunk.tool_call_id;
      toolNameFromChunk = toolEndChunk.name;
    } else if (chunk.type === 'error' || chunk.type === 'error_chunk') {
      const errorChunk = chunk as ErrorChunk;
      // An error chunk might or might not be tied to a specific tool_call_id
      toolCallId = errorChunk.tool_call_id; 
      toolNameFromChunk = errorChunk.name;
    } else {
      // console.warn(`updateToolResponse: Received unsuitable chunk type: ${chunk.type}`);
      return; // Not a chunk type this function processes
    }

    if (!message.toolResponses || !toolCallId) {
      if (!toolCallId && (chunk.type === 'error' || chunk.type === 'error_chunk')) {
        DEBUG && console.warn(`updateToolResponse: Received '${chunk.type}' without a tool_call_id. This might be a general agent error.`, chunk);
        // TODO: Handle general (non-tool-specific) errors if needed by, for example, adding to message.errors array
      }
      return;
    }

    const toolResponse = message.toolResponses.find(tr => tr.tool_call_id === toolCallId);

    if (toolResponse) {
      let parsedResult: any;
      let status: 'completed' | 'error' = 'completed';

      if (chunk.type === 'tool_end') {
        const toolEndChunk = chunk as ToolEndChunk; // Already asserted
        // Safely access content, as it's optional on ToolEndChunk interface
        if (typeof toolEndChunk.content === 'string') {
          try {
            parsedResult = JSON.parse(toolEndChunk.content);
            if (typeof parsedResult === 'object' && parsedResult !== null && parsedResult.error) {
              status = 'error';
              DEBUG && console.warn(`Tool ${toolResponse.name} (ID: ${toolCallId}) result content indicates error`, parsedResult);
              parsedResult = parsedResult.error; // Use the error object as the result
            } else if (toolResponse.execution_context?.callable_type === 'sub_agent') {
              parsedResult = parsedResult?.result ?? parsedResult;
            }
          } catch (e) {
            parsedResult = toolEndChunk.content;
            DEBUG && console.warn(`Tool result for ${toolResponse.name} (ID: ${toolCallId}) not valid JSON, using raw content.`, parsedResult);
          }
        } else if (toolEndChunk.content === null || toolEndChunk.content === undefined) {
          // Handle cases where content is explicitly null or undefined.
          // This could be a successful tool run with no specific output.
          parsedResult = toolResponse.execution_context?.callable_type === 'sub_agent' ? { status: "success", type: "sub_agent", result: null } : null;
          DEBUG && console.log(`Tool ${toolResponse.name} (ID: ${toolCallId}) ended with no content.`);
        }
      } else if (chunk.type === 'error' || chunk.type === 'error_chunk') {
        const errorChunk = chunk as ErrorChunk; // Already asserted
        parsedResult = errorChunk.error; // error property is mandatory on ErrorChunk
        status = 'error';
        DEBUG && console.warn(`Explicit error for tool ${toolResponse.name || toolNameFromChunk} (ID: ${toolCallId})`, parsedResult);
      }
      
      toolResponse.result = parsedResult;
      toolResponse.status = status;
    } else {
      DEBUG && console.warn(`updateToolResponse: Could not find existing toolResponse for tool_call_id: ${toolCallId}`);
    }
  };

  const addToolCallPlaceholder = (message: Message, chunk: StreamChunk) => {
    // This function specifically expects 'tool_start' chunks.
    if (chunk.type !== 'tool_start') {
      // console.warn(`addToolCallPlaceholder: Received unsuitable chunk type: ${chunk.type}`);
      return;
    }
    // After this check, TypeScript knows chunk is ToolStartChunk.
    const toolStartChunk = chunk as ToolStartChunk;

    if (!message.toolResponses) message.toolResponses = [];
    
    const context = toolStartChunk.execution_context;
    // Properties below are guaranteed by ToolStartChunk interface (assuming it's defined correctly)
    const placeholderId = toolStartChunk.tool_call_id;
    const toolName = toolStartChunk.name;
    const toolArguments = toolStartChunk.arguments || {}; // arguments is optional
    const icon = toolStartChunk.icon;                   // icon is optional

    const callableType = context?.callable_type;
    const executionId = context?.execution_id; // execution_id on context is optional
    const parentExecutionId = context?.parent_execution_id;

    if (!placeholderId || !toolName || !context || !executionId) {
      DEBUG && console.warn("Cannot add placeholder: Missing required IDs (tool_call_id, name, execution_id on context) from tool_start chunk", chunk);
      return;
    }
    if (message.toolResponses.some(tr => tr.tool_call_id === placeholderId)) {
      // DEBUG && console.log(`Placeholder ${placeholderId} already exists.`); // Can be noisy
      return;
    }

    const newPlaceholder: DisplayToolResponse = reactive({
      name: toolName,
      tool_call_id: placeholderId,
      execution_id: executionId, // From context
      call_id: executionId, // Assuming still valid
      arguments: toolArguments,
      result: 'Processing...',
      status: 'processing',
      execution_context: context, // The whole context from the chunk
      retryCount: 0,
      nestedToolResponses: [],
      icon: icon,
    });

    message.toolResponses.push(newPlaceholder);
    DEBUG && console.log(`Added placeholder ${placeholderId} ('${toolName}') to main list.`);

    let parentTimelineKey: string | null = null;
    const isNested = !!parentExecutionId && context.agent_name !== PRIMARY_AGENT_NAME;

    if (isNested) {
      const parentToolResponse = message.toolResponses.find(tr =>
        tr.execution_id === parentExecutionId && tr.execution_context?.callable_type === 'sub_agent'
      );
      if (parentToolResponse?.tool_call_id) {
        parentTimelineKey = parentToolResponse.tool_call_id;
        if (!subAgentTimelines[parentTimelineKey]) {
          subAgentTimelines[parentTimelineKey] = [];
        }
        subAgentTimelines[parentTimelineKey].push({ type: 'tool', data: newPlaceholder, id: placeholderId });
        DEBUG && console.log(`Added nested tool ${placeholderId} directly to timeline ${parentTimelineKey}`);
      } else {
        DEBUG && console.warn(`Parent sub-agent response with execution_id ${parentExecutionId} not found yet for nested tool ${placeholderId}. Buffering timeline addition.`);
        if (!orphanedTimelineAdditions[parentExecutionId]) orphanedTimelineAdditions[parentExecutionId] = [];
        orphanedTimelineAdditions[parentExecutionId].push(placeholderId);
      }
    } else if (callableType === 'sub_agent') { // Top-level sub-agent
      const timelineKey = placeholderId; // Use the sub-agent's own tool_call_id as the timeline key
      if (!subAgentTimelines[timelineKey]) {
        subAgentTimelines[timelineKey] = [];
        DEBUG && console.log(`Initialized timeline for top-level sub-agent ${timelineKey}`);
        
        // Check for orphaned children that belong to this new sub-agent timeline
        const myExecutionId = executionId; // The execution_id of this sub-agent
        if (orphanedTimelineAdditions[myExecutionId]) {
          DEBUG && console.log(`Processing ${orphanedTimelineAdditions[myExecutionId].length} orphaned children for parent ${timelineKey} (exec_id: ${myExecutionId})`);
          orphanedTimelineAdditions[myExecutionId].forEach(orphanToolCallId => {
            const orphanPlaceholder = message.toolResponses?.find(tr => tr.tool_call_id === orphanToolCallId);
            if (orphanPlaceholder) {
              subAgentTimelines[timelineKey].push({ type: 'tool', data: orphanPlaceholder, id: orphanToolCallId });
              DEBUG && console.log(`Added buffered nested tool ${orphanToolCallId} to timeline ${timelineKey}`);
            } else {
              DEBUG && console.error(`Could not find placeholder for buffered orphan ID ${orphanToolCallId} when processing parent ${timelineKey}`);
            }
          });
          delete orphanedTimelineAdditions[myExecutionId];
        }

        // Check for buffered content for this sub-agent
        const bufferKey = getBufferKey(executionId);
        if (subAgentContentBuffer[bufferKey]) {
          const bufferedContent = subAgentContentBuffer[bufferKey];
          const thoughtBlockId = `${timelineKey}_thought_buffered_${Date.now()}`;
          subAgentTimelines[timelineKey].push({ type: 'thought', data: { content: bufferedContent }, id: thoughtBlockId });
          delete subAgentContentBuffer[bufferKey];
          DEBUG && console.log(`Processed buffered content for sub-agent ${timelineKey} using buffer key ${bufferKey}`);
        }
      }
    }
  };

  const toggleToolResult = (callId: string) => {
    expandedTools.value[callId] = !expandedTools.value[callId];
  };

  // Function to clear tool state (e.g., on new submission)
  const clearToolState = () => {
      // Use the helper from useChatState or define locally
      const clearReactiveObjectLocal = (obj: Record<string, any>) => {
          for (const key in obj) {
              if (Object.prototype.hasOwnProperty.call(obj, key)) {
                  delete obj[key];
              }
          }
      };
      clearReactiveObjectLocal(expandedTools.value); // Clear refs by assigning empty obj or using .value
      clearReactiveObjectLocal(subAgentContentBuffer);
      clearReactiveObjectLocal(subAgentTimelines);
      clearReactiveObjectLocal(orphanedTimelineAdditions);
  };

  // --- Return state and functions ---
  return {
    expandedTools,
    subAgentContentBuffer,
    subAgentTimelines,
    // orphanedTimelineAdditions, // Might not need to be exposed if only used internally
    updateSubAgentContent,
    updateToolResponse,
    addToolCallPlaceholder,
    toggleToolResult,
    clearToolState, // Expose the clear function
    getBufferKey // Expose helper if needed elsewhere
  };
}
