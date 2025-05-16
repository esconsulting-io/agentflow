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
import { v4 as uuidv4 } from 'uuid'; // Import a UUID generator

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

  // --- DEFINE generateTimelineItemId HERE ---
  const generateTimelineItemId = (): string => {
    return `timeline_item_${uuidv4()}`; // Using uuid for better uniqueness
  };
  // --- END DEFINE ---

  // --- Logic Functions (Moved from ChatInterface) ---

  const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
    // Get the parent tool call ID (the ID of the SubAgent call)
    const parentToolCallId = chunk.parent_execution_context?.tool_call_id;
    if (!parentToolCallId) {
      DEBUG && console.warn('Missing parent tool_call_id in forwarded sub-agent chunk:', chunk);
      return;
    }

    // Ensure timeline exists
    if (!subAgentTimelines[parentToolCallId]) {
      subAgentTimelines[parentToolCallId] = [];
    }
    const timeline = subAgentTimelines[parentToolCallId];

    // Find the corresponding grouped tool response in the message
    const groupedResponse = message.groupedToolResponses?.find(group => 
      group.type === 'sub_agent' && 
      group.subAgentCall?.tool_call_id === parentToolCallId
    );

    // Handle different chunk types
    const chunkType = chunk.type;
    DEBUG && console.log(`[SubAgent ${parentToolCallId}] Processing ${chunkType} chunk`);

    if (chunkType === 'tool_start') {
      const toolStartChunk = chunk as ToolStartChunk;
      
      timeline.push({
        type: 'tool',
        id: toolStartChunk.tool_call_id || `tool_${Date.now()}`,
        data: {
          tool_call_id: toolStartChunk.tool_call_id,
          name: toolStartChunk.name,
          arguments: toolStartChunk.arguments,
          status: 'processing',
          result: null,
          agent_name: chunk.execution_context?.agent_name
        }
      });
      
      DEBUG && console.log(`[SubAgent ${parentToolCallId}] Added tool_start: ${toolStartChunk.name}`);
    } 
    else if (chunkType === 'tool_end') {
      const toolEndChunk = chunk as ToolEndChunk;
      const toolEvent = timeline.find(event => 
        event.type === 'tool' && 
        event.data?.tool_call_id === toolEndChunk.tool_call_id
      );
      
      if (toolEvent && toolEvent.type === 'tool') {
        toolEvent.data.status = toolEndChunk.has_error ? 'error' : 'completed';
        toolEvent.data.result = toolEndChunk.content;
        DEBUG && console.log(`[SubAgent ${parentToolCallId}] Updated tool_end: ${toolEndChunk.name}`);
      } else {
        DEBUG && console.warn(`[SubAgent ${parentToolCallId}] Could not find matching tool_start for tool_end:`, toolEndChunk);
      }
    }
    else if (chunkType === 'content') {
      const contentChunk = chunk as ContentChunk;
      if (contentChunk.content) {
        // Check if content contains multiple thoughts (has multiple sentences)
        const content = contentChunk.content.trim();
        
        // Also accumulate content in the groupedResponse if available
        if (groupedResponse && content) {
          if (!groupedResponse.subAgentContent) {
            groupedResponse.subAgentContent = '';
          }
          groupedResponse.subAgentContent += content;
        }
        
        if (content.includes('. ') || content.includes('.\n')) {
          // Split by sentences but preserve paragraphs
          const thoughts = content
            .split(/(?<=\. |\.\n)/)
            .filter(thought => thought.trim().length > 0);
            
          thoughts.forEach(thought => {
            timeline.push({
              type: 'thought',
              id: generateTimelineItemId(),
              data: {
                text: thought.trim(),
                agent: chunk.execution_context?.agent_name || 'SubAgent',
                isError: false,
                timestamp: Date.now()
              }
            });
          });
        } else {
          // Single thought
          timeline.push({
            type: 'thought',
            id: generateTimelineItemId(),
            data: {
              text: content,
              agent: chunk.execution_context?.agent_name || 'SubAgent',
              isError: false,
              timestamp: Date.now()
            }
          });
        }
        DEBUG && console.log(`[SubAgent ${parentToolCallId}] Added thought content: ${contentChunk.content.substring(0, 30)}...`);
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
      DEBUG && console.warn("addToolCallPlaceholder: Missing required IDs from tool_start chunk", chunk);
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
    DEBUG && console.log(`Added placeholder ${placeholderId} ('${toolName}') to main list with icon: ${icon}`);

    if (context.callable_type === 'sub_agent') {
      const timelineKey = placeholderId;
      if (!subAgentTimelines[timelineKey]) {
        subAgentTimelines[timelineKey] = [];
        DEBUG && console.log(`Initialized timeline for top-level sub-agent ${toolName} (Timeline Key: ${timelineKey})`);
        
        if (orphanedTimelineAdditions[executionId]) {
          DEBUG && console.log(`Processing ${orphanedTimelineAdditions[executionId].length} orphaned children for parent ${toolName} (Timeline Key: ${timelineKey}, Exec ID: ${executionId})`);
          orphanedTimelineAdditions[executionId].forEach(orphanToolCallId => {
            const orphanPlaceholder = message.toolResponses?.find(tr => tr.tool_call_id === orphanToolCallId);
            if (orphanPlaceholder) {
              if (!subAgentTimelines[timelineKey].find(item => item.id === orphanToolCallId)) {
                subAgentTimelines[timelineKey].push({ type: 'tool', data: orphanPlaceholder, id: orphanToolCallId });
                DEBUG && console.log(`Added buffered nested tool ${orphanToolCallId} to timeline ${timelineKey}`);
              }
            } else {
              DEBUG && console.error(`Could not find placeholder for buffered orphan ID ${orphanToolCallId}`);
            }
          });
          delete orphanedTimelineAdditions[executionId];
        }

        const bufferKey = getBufferKey(executionId);
        if (subAgentContentBuffer[bufferKey]) {
            const bufferedContent = subAgentContentBuffer[bufferKey];
            subAgentTimelines[timelineKey].push({ 
                type: 'thought', 
                data: { text: bufferedContent, agent: toolName, isError: false },
                id: generateTimelineItemId() 
            });
            delete subAgentContentBuffer[bufferKey];
            DEBUG && console.log(`Processed buffered content for sub-agent ${toolName} using buffer key ${bufferKey}`);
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
          subAgentTimelines[parentTimelineKey].push({
            type: 'tool',
            id: `tool_${toolCallId}`,
            data: {
              tool_call_id: toolCallId,
              name: chunk.name,
              arguments: chunk.arguments,
              status: 'processing',
              result: null
            }
          });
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
