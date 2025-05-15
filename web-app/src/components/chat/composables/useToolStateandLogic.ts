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
    // chunk.tool_call_id here is the Master Agent's tool_call_id for the sub-agent invocation.
    const parentToolCallId = chunk.tool_call_id;

    if (!parentToolCallId) {
        console.warn('updateSubAgentContent: parentToolCallId missing in chunk', chunk);
        return;
    }

    // Ensure the timeline for this sub-agent call exists in subAgentTimelines
    if (!subAgentTimelines[parentToolCallId]) {
        // Initialize if not present. Ensure it's reactive if subAgentTimelines is a reactive object.
        // If subAgentTimelines is a plain object managed by Vue's reactivity system (e.g., from reactive()),
        // direct assignment like this should be fine.
        subAgentTimelines[parentToolCallId] = []; // Or reactive([]) if needed and not already handled
    }
    const timeline = subAgentTimelines[parentToolCallId];

    // Extract the sub-agent's original execution context and chunk type
    const subAgentOriginalChunkType = chunk.type;
    const subAgentExecutionContext = chunk.execution_context; // Context of the agent that *produced* this event (e.g., SalesforceAgent)

    // Log for debugging what kind of chunk is being processed for the sub-agent
    // console.log(`[SubAgentTimeline:${parentToolCallId}] Processing chunk:`, chunk);

    if (subAgentOriginalChunkType === 'content') {
        const contentChunk = chunk as import('@/types/api').ContentChunk; // Use correct type
        if (typeof contentChunk.content === 'string' && subAgentExecutionContext) {
            timeline.push({
                type: 'thought', // Representing LLM output from the sub-agent
                id: `${parentToolCallId}_thought_${Date.now()}_${Math.random()}`, // Unique ID for this thought
                data: {
                    text: contentChunk.content,
                    agent: subAgentExecutionContext.agent_name || 'SubAgent',
                    timestamp: new Date().toISOString(),
                },
            });
        } else {
            console.warn('[SubAgentTimeline] Content chunk missing content or context:', chunk);
        }
    } else if (subAgentOriginalChunkType === 'tool_start') {
        const toolStartChunk = chunk as import('@/types/api').ToolStartChunk;
        // This is a tool started *by* the sub-agent.
        // The sub-agent's internal tool_call_id for *this specific tool execution* is in its own context.
        const internalToolCallId = toolStartChunk.execution_context?.tool_call_id || 
                                   toolStartChunk.tool_call_id; // Fallback to the chunk's own tool_call_id

        if (!internalToolCallId) {
            console.warn('[SubAgentTimeline] Tool_start chunk from sub-agent missing internalToolCallId:', toolStartChunk);
            return;
        }
        
        const existingToolEntry = timeline.find(event => event.type === 'tool' && event.id === internalToolCallId);
        if (!existingToolEntry) {
            timeline.push({
                type: 'tool',
                id: internalToolCallId, // ID of the tool call *within* the sub-agent
                data: {
                    tool_call_id: internalToolCallId, // Redundant but good for consistency
                    name: toolStartChunk.name || 'Unnamed SubTool',
                    arguments: toolStartChunk.arguments,
                    status: 'processing',
                    result: 'Executing...',
                    icon: toolStartChunk.icon || null,
                    agent_name: toolStartChunk.execution_context?.agent_name, // Should be sub-agent's name
                    parent_tool_call_id: parentToolCallId, // Link back to the master agent's call that initiated this sub-agent
                    timestamp: new Date().toISOString(),
                },
            });
        } else {
            // console.warn(`[SubAgentTimeline] Duplicate tool_start for internalToolCallId: ${internalToolCallId}`);
             // Optionally update if needed, though tool_start should ideally only appear once.
        }

    } else if (subAgentOriginalChunkType === 'tool_end') {
        const toolEndChunk = chunk as import('@/types/api').ToolEndChunk;
        const internalToolCallId = toolEndChunk.execution_context?.tool_call_id || 
                                   toolEndChunk.tool_call_id; // Fallback to the chunk's own tool_call_id

        if (!internalToolCallId) {
            console.warn('[SubAgentTimeline] Tool_end chunk from sub-agent missing internalToolCallId:', toolEndChunk);
            return;
        }

        const toolEvent = timeline.find(event => event.type === 'tool' && event.id === internalToolCallId);
        if (toolEvent && toolEvent.type === 'tool') { // Type guard
            toolEvent.data.result = toolEndChunk.content;
            toolEvent.data.status = toolEndChunk.has_error ? 'error' : 'completed';
             if (toolEndChunk.has_error && typeof toolEndChunk.content === 'string') {
                 try {
                    const parsedError = JSON.parse(toolEndChunk.content);
                    toolEvent.data.error_type = parsedError.error_type;
                    toolEvent.data.error_message = parsedError.error;
                } catch (e) {
                    // If content is not a JSON string, assign it directly as error message
                    toolEvent.data.error_message = toolEndChunk.content;
                }
            }
        } else {
            console.warn(`[SubAgentTimeline] No matching tool_start found for internalToolCallId: ${internalToolCallId} in timeline:`, timeline);
            // Optionally, create a tool entry if a start was missed, though this indicates a stream issue.
            // For now, we'll just log. If tool_end arrives before tool_start, the timeline might look incomplete.
        }
    } else if (subAgentOriginalChunkType === 'error' || subAgentOriginalChunkType === 'error_chunk') {
        const errorChunk = chunk as import('@/types/api').ErrorChunk;
        const internalToolCallId = errorChunk.tool_call_id || // This ID on the error chunk itself
                                   errorChunk.execution_context?.tool_call_id; // Or from its context

        if (internalToolCallId) { // If error is associated with a specific sub-agent tool call
            const toolEvent = timeline.find(event => event.type === 'tool' && event.id === internalToolCallId);
            if (toolEvent && toolEvent.type === 'tool') {
                toolEvent.data.result = errorChunk.error?.message || JSON.stringify(errorChunk.error);
                toolEvent.data.status = 'error';
                toolEvent.data.error_type = errorChunk.error?.type;
                toolEvent.data.error_message = errorChunk.error?.message;
            } else {
                // Error is from sub-agent but not tied to a specific known tool call in its timeline
                timeline.push({
                    type: 'thought', // General error log for the sub-agent
                    id: `${parentToolCallId}_error_${Date.now()}_${Math.random()}`,
                    data: {
                        text: `Error from ${subAgentExecutionContext?.agent_name || 'SubAgent'}: ${errorChunk.error?.message || JSON.stringify(errorChunk.error)}`,
                        agent: subAgentExecutionContext?.agent_name || 'SubAgent',
                        isError: true,
                        errorDetails: errorChunk.error,
                        timestamp: new Date().toISOString(),
                    }
                });
            }
        } else { // General error from the sub-agent, not tied to a specific tool it called
            timeline.push({
                type: 'thought',
                id: `${parentToolCallId}_general_error_${Date.now()}_${Math.random()}`,
                data: {
                    text: `General error from ${subAgentExecutionContext?.agent_name || 'SubAgent'}: ${errorChunk.error?.message || JSON.stringify(errorChunk.error)}`,
                    agent: subAgentExecutionContext?.agent_name || 'SubAgent',
                    isError: true,
                    errorDetails: errorChunk.error,
                    timestamp: new Date().toISOString(),
                }
            });
        }
    }
    // Add more handlers if sub-agents can emit other chunk types that need to be in their timeline
    // e.g., if a sub-agent directly signals its own 'stream_end', though this is usually handled by the parent.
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
