import { ref, reactive, type Ref } from 'vue';
// Import necessary types (Message, DisplayToolResponse, GroupedToolResponse, StreamChunk, etc.)
// Ensure these types are exported from useChatState.ts or a dedicated types file
import type { Message, DisplayToolResponse, GroupedToolResponse } from './useChatState';
import type { StreamChunk, ExecutionContext } from '@/types/api';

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
      const context = chunk.execution_context;
      const parentExecutionId = context?.parent_execution_id;
      const content = chunk.content;

      if (!parentExecutionId || typeof content !== 'string' || !context) {
        console.warn("updateSubAgentContent missing data", chunk);
        return;
      }

      // Find the parent using the *messages* ref passed into the composable
      const parentToolResponse = message.toolResponses?.find(tr =>
        tr.execution_id === parentExecutionId && tr.execution_context?.callable_type === 'sub_agent'
      );
      const parentTimelineKey = parentToolResponse?.tool_call_id;

      if (!parentTimelineKey) {
        const bufferKey = getBufferKey(parentExecutionId); // Use local helper
        if (!subAgentContentBuffer[bufferKey]) subAgentContentBuffer[bufferKey] = "";
        subAgentContentBuffer[bufferKey] += content;
        return;
      }

      if (!subAgentTimelines[parentTimelineKey]) {
        subAgentTimelines[parentTimelineKey] = [];
        const bufferKey = getBufferKey(parentExecutionId); // Use local helper
        if (subAgentContentBuffer[bufferKey]) {
          const bufferedContent = subAgentContentBuffer[bufferKey];
          const thoughtBlockId = `${parentTimelineKey}_thought_buffered_${Date.now()}`;
          subAgentTimelines[parentTimelineKey].push({
            type: 'thought',
            data: { content: bufferedContent },
            id: thoughtBlockId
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
          timeline.push({
              type: 'thought',
              data: { content: content },
              id: thoughtBlockId
          });
      }
      }
  };

  const updateToolResponse = (message: Message, chunk: StreamChunk) => {
      const toolCallId = chunk.tool_call_id;
      if (!message.toolResponses || !toolCallId) return;

      const toolResponse = message.toolResponses.find(tr => tr.tool_call_id === toolCallId);

      if (toolResponse) {
          let parsedResult: any;
          let status: 'completed' | 'error' = 'completed';

          if (chunk.type === 'error' && chunk.error) {
            parsedResult = chunk.error;
            status = 'error';
            DEBUG && console.warn(`Received explicit error chunk for tool ${toolResponse.name} (ID: ${toolCallId})`, parsedResult);
          } else if (chunk.content) {
            try {
              parsedResult = JSON.parse(chunk.content);
              if (typeof parsedResult === 'object' && parsedResult !== null && parsedResult.error) {
                status = 'error';
                DEBUG && console.warn(`Tool ${toolResponse.name} (ID: ${toolCallId}) result content indicates error`, parsedResult);
                parsedResult = parsedResult.error;
              }
              else if (toolResponse.execution_context?.callable_type === 'sub_agent') {
                parsedResult = parsedResult?.result ?? parsedResult;
              }
            } catch (e) {
              parsedResult = chunk.content;
               DEBUG && console.warn(`Tool result for ${toolResponse.name} (ID: ${toolCallId}) not valid JSON, using raw content.`, parsedResult);
               if (chunk.type === 'error') {
                   status = 'error';
               }
            }
          } else if (chunk.type === 'error') {
             parsedResult = '[Error reported with no details]';
             status = 'error';
          } else {
            parsedResult = '[No result content provided]';
            status = 'completed';
          }
          toolResponse.result = parsedResult;
          toolResponse.status = status;
      } else {
           DEBUG && console.warn(`updateToolResponse: Received ${chunk.type} for unknown tool_call_id: ${toolCallId}`);
      }
  };

  const addToolCallPlaceholder = (message: Message, chunk: StreamChunk) => {
      if (!message.toolResponses) message.toolResponses = [];
      const context = chunk.execution_context;
      const placeholderId = chunk.tool_call_id;
      const toolName = chunk.name;
      const callableType = context?.callable_type;
      const toolArguments = chunk.arguments || {};
      const executionId = context?.execution_id;
      const parentExecutionId = context?.parent_execution_id;

      if (!placeholderId || !toolName || !context || !executionId) {
         DEBUG && console.warn("Cannot add placeholder: Missing required IDs, name, or context", chunk);
        return;
      }
      if (message.toolResponses.some(tr => tr.tool_call_id === placeholderId)) {
         DEBUG && console.log(`Placeholder ${placeholderId} already exists.`);
        return;
      }

      const newPlaceholder: DisplayToolResponse = reactive({ // Make the object itself reactive
        name: toolName,
        tool_call_id: placeholderId,
        execution_id: executionId,
        call_id: executionId, // Assuming still valid
        arguments: toolArguments,
        result: 'Processing...',
        status: 'processing',
        execution_context: context,
        retryCount: 0,
        nestedToolResponses: [], // This might not be used with timeline approach
        icon: chunk.icon,
      });

      message.toolResponses.push(newPlaceholder); // Add the reactive object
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
          subAgentTimelines[parentTimelineKey].push({
           type: 'tool',
            data: newPlaceholder, // Add reactive placeholder data
            id: placeholderId
          });
           DEBUG && console.log(`Added nested tool ${placeholderId} directly to timeline ${parentTimelineKey}`);
        } else {
           DEBUG && console.warn(`Parent sub-agent response with execution_id ${parentExecutionId} not found yet for nested tool ${placeholderId}. Buffering timeline addition.`);
          if (!orphanedTimelineAdditions[parentExecutionId]) {
            orphanedTimelineAdditions[parentExecutionId] = [];
          }
          orphanedTimelineAdditions[parentExecutionId].push(placeholderId);
        }
      } else if (callableType === 'sub_agent') {
        const timelineKey = placeholderId;
        if (!subAgentTimelines[timelineKey]) {
          subAgentTimelines[timelineKey] = [];
           DEBUG && console.log(`Initialized timeline for top-level sub-agent ${timelineKey}`);

          const myExecutionId = executionId;
          if (orphanedTimelineAdditions[myExecutionId]) {
             DEBUG && console.log(`Processing ${orphanedTimelineAdditions[myExecutionId].length} orphaned children for parent ${timelineKey} (exec_id: ${myExecutionId})`);
            orphanedTimelineAdditions[myExecutionId].forEach(orphanToolCallId => {
              const orphanPlaceholder = message.toolResponses?.find(tr => tr.tool_call_id === orphanToolCallId);
              if (orphanPlaceholder) {
                subAgentTimelines[timelineKey].push({
                  type: 'tool',
                  data: orphanPlaceholder, // Use existing reactive placeholder
                  id: orphanToolCallId
                });
                 DEBUG && console.log(`Added buffered nested tool ${orphanToolCallId} to timeline ${timelineKey}`);
              } else {
                 DEBUG && console.error(`Could not find placeholder for buffered orphan ID ${orphanToolCallId} when processing parent ${timelineKey}`);
              }
            });
            delete orphanedTimelineAdditions[myExecutionId];
          }

          const bufferKey = getBufferKey(executionId); // Use local helper
          if (subAgentContentBuffer[bufferKey]) {
            const bufferedContent = subAgentContentBuffer[bufferKey];
            const thoughtBlockId = `${timelineKey}_thought_buffered_${Date.now()}`;
            subAgentTimelines[timelineKey].push({
               type: 'thought',
               data: { content: bufferedContent },
               id: thoughtBlockId
             });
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
