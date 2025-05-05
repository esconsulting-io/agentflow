<script setup lang="ts">
import { ref, reactive, onMounted, onUnmounted, nextTick, toRaw, computed } from 'vue'
import { marked } from 'marked'
import hljs from 'highlight.js'
import { PaperAirplaneIcon, ChevronDownIcon, ChevronRightIcon, ArrowPathIcon, XCircleIcon, ClipboardDocumentIcon } from '@heroicons/vue/24/solid'
import type { StreamChunk, ToolResponse as ApiToolResponse, AgentResponse, ExecutionContext } from '@/types/api'
import { useToolStore } from '@/stores/tools'
import { debounce, DebouncedFunc } from 'lodash-es'
import { CalculatorIcon, CloudIcon } from '@heroicons/vue/24/outline'

const DEBUG = process.env.NODE_ENV !== 'production';

interface DisplayToolResponse extends ApiToolResponse {
  parent_tool_call_id?: string | null;
  execution_id?: string | null;
  sub_agent_context?: string | null;
  status?: 'processing' | 'completed' | 'error';
  accumulatedContent?: string;
  execution_context?: ExecutionContext | null;
  nestedToolResponses?: DisplayToolResponse[];
  tool_call_id?: string | null;
  arguments?: any;
  retryCount?: number;
  icon?: string | null;
  result: any;
  name: string;
}

interface Message {
  role: 'user' | 'assistant' | 'error'
  content: string
  toolResponses?: DisplayToolResponse[]
  isRetryMessage?: boolean
}

interface ToolResultState {
  [key: string]: boolean;
}

interface GroupedToolResponse {
  id: string; // Unique ID for the group (tool_call_id or a generated ID)
  type: 'tool' | 'sub_agent'; // Distinguish group type
  name: string;
  icon: string | null; // Might be less relevant for sub-agent group itself
  status: 'processing' | 'completed' | 'error' | 'mixed'; // Overall status
  count: number; // Only relevant for type 'tool'
  calls: DisplayToolResponse[]; // Array of the original calls (for type 'tool')
  // Add reference to the original sub-agent DisplayToolResponse for easy access
  subAgentCall?: DisplayToolResponse; // Only relevant for type 'sub_agent'
}

const messages = ref<Message[]>([])
const newMessage = ref('')
const isLoading = ref(false)
const toolStore = useToolStore()
const expandedTools = ref<ToolResultState>({})

// Buffer for sub-agent content arriving before the placeholder
// Key: parent_tool_call_id (sub-agent's ID), Value: buffered content string
const subAgentContentBuffer = reactive<Record<string, string>>({});

// Structure to hold processed timeline events for each sub-agent call
// Key: parent_tool_call_id (sub-agent's ID)
const subAgentTimelines = reactive<Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>>>({});

const MIN_INDICATOR_DISPLAY_MS = 1000; // Minimum time (1 second)

const activeToolCallInfo = ref<{ name: string; icon: string | null } | null>(null);
const lastIndicatorUpdateTime = ref<number>(0); // Tracks when the indicator text *actually* changed
const pendingIndicatorTimeoutId = ref<ReturnType<typeof setTimeout> | null>(null); // Stores ID of pending timer
const hasFinalContentStarted = ref(false); // Track if final response has started

const MAX_BUFFER_SIZE = 1024 * 1024; // 1MB max buffer size

const MAX_RETRIES = 3;
const RETRY_DELAYS = [1000, 3000, 5000]; // Increasing backoff
let retryCount = ref(0);
const isRetrying = ref(false);

const PRIMARY_AGENT_NAME = "MasterAgent"; // Move hardcoded name to constant

const getBufferKey = (executionId: string) => `buffer_${executionId}`;

const getMarkedContent = (content: string) => {
  try {
    const rawHtml = marked(content);
    // *** SECURITY NOTE: Using v-html is risky if 'content' can contain user-generated
    //                  or untrusted input. Sanitize the HTML before returning it.
    //                  Example using DOMPurify (install it first):
    // return DOMPurify.sanitize(rawHtml); 
    return rawHtml; // Current implementation (potentially unsafe)
  } catch (e) {
    DEBUG && console.error('[ChatInterface] Error rendering markdown:', e);
    return `<p>Error rendering content.</p>`
  }
}

const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
  const context = chunk.execution_context;
  const parentExecutionId = context?.parent_execution_id;
  const content = chunk.content;

  if (!parentExecutionId || typeof content !== 'string' || !context) {
    console.warn("updateSubAgentContent missing data", chunk);
    return;
  }

  // Find the parent DisplayToolResponse using the parentExecutionId
  const parentToolResponse = message.toolResponses?.find(tr =>
    tr.execution_id === parentExecutionId && tr.execution_context?.callable_type === 'sub_agent'
  );
  const parentTimelineKey = parentToolResponse?.tool_call_id;

  if (!parentTimelineKey) {
    // Always use the SAME key format for buffering
    const bufferKey = getBufferKey(parentExecutionId);
    if (!subAgentContentBuffer[bufferKey]) subAgentContentBuffer[bufferKey] = "";
    subAgentContentBuffer[bufferKey] += content;
      return;
  }

  // Use the parentTimelineKey to access the timeline
  if (!subAgentTimelines[parentTimelineKey]) {
    subAgentTimelines[parentTimelineKey] = [];
    
    // Use same key format when checking buffer
    const bufferKey = getBufferKey(parentExecutionId);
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

  // Append to existing thought or create new one
  if (lastEvent && lastEvent.type === 'thought') {
      lastEvent.data.content += content;
  } else {
      // Only add if content is not empty/whitespace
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
  const toolCallId = chunk.tool_call_id; // The LLM ID identifying the call
  if (!message.toolResponses || !toolCallId) return;

  // Find the original toolResponse object using the LLM's tool_call_id
  // Corrected: Check against the 'tool_call_id' field on DisplayToolResponse
  const toolResponse = message.toolResponses.find(tr => tr.tool_call_id === toolCallId);

  if (toolResponse) {
      // console.log(`updateToolResponse: Found tool response for ${toolResponse.name} (ID: ${toolCallId}). Updating status/result.`);
      let parsedResult: any;
      let status: 'completed' | 'error' = 'completed'; // Assume completed unless error found

      if (chunk.type === 'error' && chunk.error) {
        parsedResult = chunk.error; // Use the structured error object directly
        status = 'error';
        console.warn(`Received explicit error chunk for tool ${toolResponse.name} (ID: ${toolCallId})`, parsedResult);
      } else if (chunk.content) {
        // Try parsing content, could be JSON result or error structure
        try {
          parsedResult = JSON.parse(chunk.content);
          // Check if the parsed content *is* an error structure (common pattern)
          if (typeof parsedResult === 'object' && parsedResult !== null && parsedResult.error) {
            status = 'error';
            console.warn(`Tool ${toolResponse.name} (ID: ${toolCallId}) result content indicates error`, parsedResult);
            parsedResult = parsedResult.error; // Extract the inner error message/object
          }
          // Handle sub-agent structured result {result: ..., status: ...}
          else if (toolResponse.execution_context?.callable_type === 'sub_agent') {
             // Extract the actual 'result' field if present, otherwise keep parsed obj
            parsedResult = parsedResult?.result ?? parsedResult;
             // We don't set status based on parsedResult.status here, chunk.type determines that
          }
        } catch (e) {
          // Content wasn't JSON, use raw content
          parsedResult = chunk.content;
          console.warn(`Tool result for ${toolResponse.name} (ID: ${toolCallId}) not valid JSON, using raw content.`, parsedResult);
           // If the chunk type was 'error' but content wasn't JSON, still mark as error
           if (chunk.type === 'error') {
               status = 'error';
           }
        }
      } else if (chunk.type === 'error') {
         // Error chunk with no content/error object? Mark as error with placeholder.
         parsedResult = '[Error reported with no details]';
         status = 'error';
      } else {
        // tool_end chunk with no content
        parsedResult = '[No result content provided]';
        status = 'completed'; // Still completed, just no data
      }

      // Update the reactive properties of the existing toolResponse object
      toolResponse.result = parsedResult;
      toolResponse.status = status;

      // console.log(`Updated tool response for ${toolResponse.name} (ID: ${toolCallId}), Status: ${status}`); // Can be noisy
  } else {
      DEBUG && console.warn(`updateToolResponse: Received ${chunk.type} for unknown tool_call_id: ${toolCallId}`);
  }
};

// Add a new reactive structure to hold *references* to orphaned placeholders
// Key: parentExecutionId, Value: Array of child tool_call_ids that are waiting
const orphanedTimelineAdditions = reactive<Record<string, string[]>>({});

const addToolCallPlaceholder = (
  message: Message,
  chunk: StreamChunk
) => {
  if (!message.toolResponses) message.toolResponses = [];
  const context = chunk.execution_context;
  const placeholderId = chunk.tool_call_id;
  const toolName = chunk.name;
  const callableType = context?.callable_type;
  const toolArguments = chunk.arguments;
  const executionId = context?.execution_id;
  const parentExecutionId = context?.parent_execution_id;

  // Ensure required fields are present
  if (!placeholderId || !toolName || !context || !executionId) {
    DEBUG && console.warn("Cannot add placeholder: Missing required IDs, name, or context", chunk);
    return;
  }

  // Avoid adding duplicate placeholders
  if (message.toolResponses.some(tr => tr.tool_call_id === placeholderId)) {
    DEBUG && console.log(`Placeholder ${placeholderId} already exists.`);
    return;
  }

  // --- Create the placeholder object FIRST ---
  const newPlaceholder: DisplayToolResponse = {
    name: toolName,
    tool_call_id: placeholderId,
    execution_id: executionId,
    call_id: executionId, // Still assuming this is okay
    arguments: toolArguments,
    result: 'Processing...',
    status: 'processing',
    execution_context: context,
    retryCount: 0,
    nestedToolResponses: [],
    icon: chunk.icon,
  };
  const reactiveNewPlaceholder = reactive(newPlaceholder);

  // *** FIX: Always add the placeholder to the main list immediately ***
  message.toolResponses.push(reactiveNewPlaceholder);
  DEBUG && console.log(`Added placeholder ${placeholderId} ('${toolName}') to main list.`);

  // --- Now handle nesting and timeline logic ---
  let parentTimelineKey: string | null = null;
  const isNested = !!parentExecutionId && context.agent_name !== PRIMARY_AGENT_NAME;

  if (isNested) {
    // Try to find the parent *now*
    const parentToolResponse = message.toolResponses.find(tr =>
      tr.execution_id === parentExecutionId && tr.execution_context?.callable_type === 'sub_agent'
    );

    if (parentToolResponse?.tool_call_id) {
      // Parent found, add directly to timeline
      parentTimelineKey = parentToolResponse.tool_call_id;
      if (!subAgentTimelines[parentTimelineKey]) {
        subAgentTimelines[parentTimelineKey] = [];
      }
      subAgentTimelines[parentTimelineKey].push({
       type: 'tool',
        data: reactiveNewPlaceholder, // Add the placeholder data
        id: placeholderId
      });
      DEBUG && console.log(`Added nested tool ${placeholderId} directly to timeline ${parentTimelineKey}`);
    } else {
      // Parent *still* not found (placeholder might exist but timeline key missing?), buffer the *ID* for later timeline addition
      DEBUG && console.warn(`Parent sub-agent response with execution_id ${parentExecutionId} not found yet for nested tool ${placeholderId}. Buffering timeline addition.`);
      if (!orphanedTimelineAdditions[parentExecutionId]) {
        orphanedTimelineAdditions[parentExecutionId] = [];
      }
      // Store the ID of the placeholder that needs adding to the timeline later
      orphanedTimelineAdditions[parentExecutionId].push(placeholderId);
    }
  } else if (callableType === 'sub_agent') {
    // Initialize timeline for this new top-level sub-agent
    const timelineKey = placeholderId; // Use its own tool_call_id as the key
    if (!subAgentTimelines[timelineKey]) {
      subAgentTimelines[timelineKey] = [];
      DEBUG && console.log(`Initialized timeline for top-level sub-agent ${timelineKey}`);

      // Check for and process any children that were waiting for this parent
      const myExecutionId = executionId;
      if (orphanedTimelineAdditions[myExecutionId]) {
        DEBUG && console.log(`Processing ${orphanedTimelineAdditions[myExecutionId].length} orphaned children for parent ${timelineKey} (exec_id: ${myExecutionId})`);
        orphanedTimelineAdditions[myExecutionId].forEach(orphanToolCallId => {
          // Find the already existing placeholder for the orphan
          const orphanPlaceholder = message.toolResponses?.find(tr => tr.tool_call_id === orphanToolCallId);
          if (orphanPlaceholder) {
            // Add the existing placeholder's data to this parent's timeline
            subAgentTimelines[timelineKey].push({
              type: 'tool',
              data: orphanPlaceholder, // Use the existing reactive placeholder
              id: orphanToolCallId
            });
            DEBUG && console.log(`Added buffered nested tool ${orphanToolCallId} to timeline ${timelineKey}`);
  } else {
            DEBUG && console.error(`Could not find placeholder for buffered orphan ID ${orphanToolCallId} when processing parent ${timelineKey}`);
          }
        });
        delete orphanedTimelineAdditions[myExecutionId]; // Clear the buffer
      }

      // Check content buffer (existing logic)
      const bufferKey = getBufferKey(executionId);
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

marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    code(code, language) {
      if (language && hljs.getLanguage(language)) {
        try {
          return `<pre><code class="hljs language-${language}">${hljs.highlight(code, { language }).value}</code></pre>`
        } catch (err) {
          console.error('Highlight.js error:', err)
        }
      }
      try {
        return `<pre><code class="hljs">${hljs.highlightAuto(code).value}</code></pre>`
      } catch (err) {
        console.error('Highlight.js auto error:', err)
        return `<pre><code>${code}</code></pre>`
      }
    }
  }
})

const toggleToolResult = (callId: string) => {
  expandedTools.value[callId] = !expandedTools.value[callId];
}

const prettyPrint = (result: any): string => {
  if (typeof result === 'string') {
    try {
      return JSON.stringify(JSON.parse(result), null, 2)
    } catch {
      return result
    }
  }
  try {
    return JSON.stringify(result, null, 2)
  } catch (e) {
    DEBUG && console.error('[ChatInterface] Error pretty printing result:', e);
    return '[Error displaying result]'
  }
}

const setIndicator = (newName: string | null, newIcon: string | null = null) => {
  // Clear any pending timeout *regardless* of whether setting or clearing
  if (pendingIndicatorTimeoutId.value) {
    clearTimeout(pendingIndicatorTimeoutId.value);
    pendingIndicatorTimeoutId.value = null;
    // console.log("Cleared pending timeout"); // Debug
  }

  const now = Date.now();

  if (newName) {
    // Setting a new tool name and icon
    activeToolCallInfo.value = { name: newName, icon: newIcon };
    lastIndicatorUpdateTime.value = now; // Record time of actual display change
    // console.log(`Indicator SET: ${newName}`); // Debug
  } else {
    // Clearing the indicator
    const elapsed = now - lastIndicatorUpdateTime.value;
    const remainingTime = MIN_INDICATOR_DISPLAY_MS - elapsed;

    if (remainingTime > 0 && activeToolCallInfo.value !== null) {
        // If min time hasn't passed AND there's an indicator to clear, delay clearing
        // console.log(`Indicator CLEAR requested, delaying by ${remainingTime}ms`); // Debug
    pendingIndicatorTimeoutId.value = setTimeout(() => {
            activeToolCallInfo.value = null;
            // No need to update lastIndicatorUpdateTime when clearing after delay
            // console.log("Indicator CLEARED after delay"); // Debug
            pendingIndicatorTimeoutId.value = null; // Clear timeout ID after execution
        }, remainingTime);
    } else {
        // Min time already passed OR nothing to clear, clear immediately
        if (activeToolCallInfo.value !== null) {
            // console.log("Indicator CLEAR immediately (min time passed or already null)"); // Debug
            activeToolCallInfo.value = null;
            // No need to update lastIndicatorUpdateTime when clearing immediately either
        }
    }
  }
};

// Create debounced version of submit
let debouncedSubmit: DebouncedFunc<() => Promise<void>> | null = null;
const DEBOUNCE_MS = 300;

// Add ref for the message container
const messageContainer = ref<HTMLDivElement | null>(null);
const autoScroll = ref(true); // User preference

// Create scroll function
const scrollToBottom = async () => {
  if (!autoScroll.value || !messageContainer.value) return;
  
  await nextTick(); // Wait for DOM update
  // Check again in case component unmounted during nextTick
  if (messageContainer.value) {
      messageContainer.value.scrollTop = messageContainer.value.scrollHeight;
  }
};

// Helper function to clear reactive objects by removing their keys
const clearReactiveObject = (obj: Record<string, any>) => {
  const rawObj = toRaw(obj); // Get the underlying object
  for (const key in rawObj) {
    if (Object.prototype.hasOwnProperty.call(rawObj, key)) {
      delete obj[key]; // Delete the key on the reactive proxy
    }
  }
};

// *** NEW Computed Property for Grouping Tool Responses ***
const groupedToolResponses = computed((): GroupedToolResponse[] => {
  const lastMessage = messages.value.length > 0 ? messages.value[messages.value.length - 1] : null;
  if (!lastMessage || lastMessage.role !== 'assistant' || !lastMessage.toolResponses || lastMessage.toolResponses.length === 0) {
    return [];
  }

  // Get ALL top-level responses associated with the primary agent
  const topLevelResponses = lastMessage.toolResponses.filter(
    tr => !tr.parent_tool_call_id && tr.execution_context?.agent_name === PRIMARY_AGENT_NAME
  );

  if (topLevelResponses.length === 0) return [];

  const groups: GroupedToolResponse[] = [];
  let currentToolGroup: GroupedToolResponse | null = null;

  for (const response of topLevelResponses) {
    const isSubAgent = response.execution_context?.callable_type === 'sub_agent';
    const isTool = response.execution_context?.callable_type === 'tool';

    if (isTool) {
      // --- Handle Tool Calls ---
      if (currentToolGroup && response.name === currentToolGroup.name && currentToolGroup.type === 'tool') {
        // Add to existing tool group
        currentToolGroup.calls.push(response);
        currentToolGroup.count++;
      } else {
        // Start a new tool group
        currentToolGroup = {
          id: response.tool_call_id || `${response.name}_${Date.now()}_${Math.random()}`,
          type: 'tool', // Explicitly set type
          name: response.name || 'Unnamed Tool',
          icon: response.icon || null,
          status: 'processing', // Will be updated later
          count: 1,
          calls: [response],
          subAgentCall: undefined, // Not applicable
        };
        groups.push(currentToolGroup);
      }
    } else if (isSubAgent) {
       // --- Handle Sub-Agent Calls ---
       // Each sub-agent call forms its own group
       const subAgentGroup: GroupedToolResponse = {
         id: response.tool_call_id || `${response.name}_${Date.now()}_${Math.random()}`, // Use its tool_call_id
         type: 'sub_agent', // Explicitly set type
         name: response.name || 'Unnamed Sub-Agent',
         icon: response.icon || 'sub_agent_icon', // Use specific icon or placeholder
         status: response.status || 'processing', // Use its direct status
         count: 1, // Not really applicable for grouping, but set to 1
         calls: [], // Not applicable for showing individual calls directly
         subAgentCall: response, // Store the reference
       };
       groups.push(subAgentGroup);
       currentToolGroup = null; // Reset tool group sequence if interrupted by sub-agent
    } else {
        // Handle other potential top-level types if necessary
        currentToolGroup = null; // Reset tool group sequence
    }
  }

  // Determine the overall status for TOOL groups (Sub-agent status is already set)
  groups.forEach(group => {
    if (group.type === 'tool') {
        const statuses = new Set(group.calls.map(call => call.status || 'processing'));
        if (statuses.has('error')) {
            group.status = statuses.size > 1 ? 'mixed' : 'error';
        } else if (statuses.has('processing')) {
            group.status = statuses.size > 1 ? 'mixed' : 'processing';
        } else if (statuses.has('completed')) {
            group.status = 'completed';
        } else {
            group.status = 'processing';
        }
        if (group.calls.length > 0) {
            group.icon = group.calls[0].icon || null;
        }
    }
     // For sub-agents, ensure status is at least 'processing' if null/undefined initially
     else if (group.type === 'sub_agent' && !group.status) {
         group.status = 'processing';
     }
  });

  return groups;
});

const splitRunningText = (toolName: string | null | undefined): string[] => {
  const text = `Running ${toolName || ''}...`;
  return text.split('');
};

const copyToClipboard = async (text: string) => {
  try {
    await navigator.clipboard.writeText(text);
    // Use DEBUG correctly now
    DEBUG && console.log('Copied to clipboard'); 
  } catch (err) {
    console.error('Failed to copy text: ', err);
    // Optional: Show basic error feedback to the user
  }
};

// In setup code, setup the debounced function
onMounted(() => {
  debouncedSubmit = debounce(async () => {
    if (!newMessage.value.trim() || isLoading.value) return;
    
    // *** FIX: Reset state variables at the START of a new submission ***
    hasFinalContentStarted.value = false; // Reset final content flag
    activeToolCallInfo.value = null; // Reset indicator
    if (pendingIndicatorTimeoutId.value) { // Clear any pending indicator timeout
        clearTimeout(pendingIndicatorTimeoutId.value);
        pendingIndicatorTimeoutId.value = null;
    }
    // Clear buffers/timelines holding potentially stale state from previous runs
    clearReactiveObject(subAgentContentBuffer);
    clearReactiveObject(subAgentTimelines);
    clearReactiveObject(orphanedTimelineAdditions); // <-- **Reset the orphan buffer**
    // Also clear the expanded state for tools from previous messages
    clearReactiveObject(expandedTools.value);

    const userMessageContent = newMessage.value;
  messages.value.push({
    role: 'user',
    content: userMessageContent
      // No toolResponses on user message
    });
    scrollToBottom();

    newMessage.value = '';
    isLoading.value = true;
    retryCount.value = 0; // Reset retry count for the overall request
    
    const fetchWithRetry = async () => {
      try {
        isRetrying.value = retryCount.value > 0;
        
    const response = await fetch('/api/agent', {
      method: 'POST',
          headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: userMessageContent,
        history: messages.value.slice(0, -1).map(msg => ({
          role: msg.role,
          content: msg.content,
        })),
        stream: toolStore.streamingEnabled,
        enabled_tools: toolStore.getSelectedTools()
          }),
          // Add timeout to prevent hanging connections
          signal: AbortSignal.timeout(30000) // 30 second timeout
        });

    if (!response.ok) {
        const errorData = await response.json().catch(() => ({ detail: 'Failed to fetch response' }))
        throw new Error(errorData.detail || `HTTP error! status: ${response.status}`)
    }

    if (toolStore.streamingEnabled) {
      const assistantMessage: Message = reactive({
        role: 'assistant',
        content: '',
            toolResponses: [] // **Crucial: Start with fresh tool responses**
          });
          messages.value.push(assistantMessage);
          scrollToBottom();

          // Reset flags specific to this stream processing run
      hasFinalContentStarted.value = false;

      // No need to call setIndicator(null) here, isLoading handles initial state
      
      const reader = response.body?.getReader()
      if (!reader) throw new Error('Response body is null')
      
      const decoder = new TextDecoder()
          let buffer = ''; // <--- Add buffer variable
      
      while (true) {
            try {
        const { done, value } = await reader.read()
              if (done) {
                // Try to process any remaining complete chunks in buffer
                if (buffer.trim()) {
                  const lastBoundary = buffer.lastIndexOf('\n\n');
                  if (lastBoundary > 0) {
                    processBuffer(buffer.substring(0, lastBoundary), assistantMessage);
                  } else {
                    DEBUG && console.warn("Stream ended with unprocessed buffer:", buffer.substring(0, 100) + "...");
                  }
                }
                break;
              }

              // Check buffer size
              if (buffer.length > MAX_BUFFER_SIZE) {
                DEBUG && console.error("Buffer exceeded maximum size, clearing.");
                buffer = "";
                messages.value.push({ role: 'error', content: 'Response exceeded size limit' });
                scrollToBottom();
              }

              buffer += decoder.decode(value, { stream: true });
              // *** Call processBuffer synchronously ***
              buffer = processBuffer(buffer, assistantMessage); // No await

            } catch (error) {
              DEBUG && console.error('Stream reading error:', error);
              messages.value.push({ role: 'error', content: 'Connection error while receiving data' });
              scrollToBottom();
              break; // Exit loop on stream read error
            }
          }

          // Final cleanup clear if loop finishes unexpectedly
          if (!hasFinalContentStarted.value && activeToolCallInfo.value) {
              setIndicator(null, null);
          }
        } else {
           // Non-streaming response handling (remains the same)
          const data: AgentResponse = await response.json()
          messages.value.push({
            role: 'assistant',
            content: data.content,
             toolResponses: data.tool_results?.map(tr => ({...tr, status: tr.error ? 'error' : 'completed'} as DisplayToolResponse)) || [] // Ensure status is set and starts fresh
          })
           setIndicator(null, null); // Clear indicator for non-streaming
        }
        
        isRetrying.value = false;
        
      } catch (error: unknown) {
        DEBUG && console.error('Error during fetch:', error);
        
        if (retryCount.value < MAX_RETRIES) {
          // Show retry indication
          const existingRetryMsgIndex = messages.value.findIndex(m => m.role === 'error' && m.isRetryMessage);
          const retryMsg = `Connection issue. Retrying in ${RETRY_DELAYS[retryCount.value]/1000}s... (${retryCount.value + 1}/${MAX_RETRIES})`;

          if (existingRetryMsgIndex === -1) {
            messages.value.push({
              role: 'error',
              content: retryMsg,
              isRetryMessage: true
            });
          } else {
            messages.value[existingRetryMsgIndex].content = retryMsg; // Update existing retry message
          }
          
          // Increment and retry with delay
          retryCount.value++;
          await new Promise(resolve => setTimeout(resolve, RETRY_DELAYS[retryCount.value-1]));
          return fetchWithRetry(); // Recursively retry
        } else {
          // Max retries reached
          messages.value = messages.value.filter(m => !m.isRetryMessage);
          
          // Safely access error message
          let errorMessage = 'Connection failed after multiple attempts.';
          if (error instanceof Error) {
             errorMessage = error.message || errorMessage; // Use Error message if available
          } else if (typeof error === 'string') {
             errorMessage = error; // Use string error directly
          }
          
          messages.value.push({
            role: 'error',
            content: errorMessage // Use the safe error message
          });
          isRetrying.value = false;
        }
      } finally {
        if (!isRetrying.value) {
          isLoading.value = false;
        }
      }
    };
    
    await fetchWithRetry();
  }, DEBOUNCE_MS);
});

// Clean up on unmount to avoid memory leaks
onUnmounted(() => {
  if (debouncedSubmit) {
    debouncedSubmit.cancel();
  }
  if (pendingIndicatorTimeoutId.value) { // Also clear indicator timeout on unmount
    clearTimeout(pendingIndicatorTimeoutId.value);
  }
});

// FIX: Make processBuffer synchronous (remove async/await)
// It should return the remaining unprocessed part of the buffer
function processBuffer(buffer: string, assistantMessage: Message): string {
  let boundaryIndex;
  while ((boundaryIndex = buffer.indexOf('\n\n')) >= 0) {
    const messageString = buffer.substring(0, boundaryIndex).trim();
    buffer = buffer.substring(boundaryIndex + 2);

    const lines = messageString.split('\n').filter(line => line.trim().startsWith('data:'));
        for (const line of lines) {
          try {
            const jsonData = line.substring(5).trim();
            if (!jsonData) continue;

        if (!(jsonData.startsWith('{') && jsonData.endsWith('}'))) {
           DEBUG && console.warn('[ChatInterface] Invalid JSON structure detected:', jsonData.substring(0,100)+"...");
           continue;
        }

            const data = JSON.parse(jsonData) as StreamChunk;
        // *** Call handleStreamChunk synchronously ***
        handleStreamChunk(data, assistantMessage);

      } catch (e: any) {
        DEBUG && console.error('[ChatInterface] Error parsing stream chunk JSON:', e.message, 'Raw line:', line.substring(0, 100) + "...");
      }
    }
  }
  return buffer;
}

// Define the missing function to handle individual chunks
function handleStreamChunk(data: StreamChunk, targetMessage: Message) {
            const context = data.execution_context;

            if (data.type === 'content') {
    if (context?.agent_name && context.agent_name !== PRIMARY_AGENT_NAME) {
      updateSubAgentContent(targetMessage, data);
              } else {
                     if (!hasFinalContentStarted.value) {
                         setIndicator(null, null);
                         hasFinalContentStarted.value = true;
                     }
      targetMessage.content += data.content || "";
      scrollToBottom(); // Scroll as content arrives
              }
            } else if (data.type === 'tool_start') {
    addToolCallPlaceholder(targetMessage, data);
              if (data.name) {
      setIndicator(data.name, data.icon ?? null);
              }
            } else if (data.type === 'tool_end' || data.type === 'error') {
    updateToolResponse(targetMessage, data);
    // Potentially clear indicator here if this tool was the active one,
    // but the current logic handles this when final content starts or stream ends
            } else if (data.type === 'stream_end') {
    DEBUG && console.log('Stream ended.'); // Use DEBUG flag
              if (!hasFinalContentStarted.value) {
                setIndicator(null, null);
              }
            } else if (data.type === 'stream_start') {
    // No specific action needed, maybe log if DEBUG is on
    DEBUG && console.log('Stream started.'); // Use DEBUG flag
            } else {
    DEBUG && console.warn("Received unknown chunk type:", data); // Use DEBUG flag
  }
}

// Add retry functionality for failed tool calls
const retryToolCall = async (toolResponse: DisplayToolResponse) => {
  if (!toolResponse || toolResponse.status !== 'error') return;

  // Show retrying state
  toolResponse.status = 'processing';
  toolResponse.result = 'Retrying...';
  toolResponse.retryCount = (toolResponse.retryCount || 0) + 1; // Increment retry count *once* per attempt

  try {
    // *** IMPORTANT: Requires backend endpoint '/api/retry-tool' ***
    const response = await fetch('/api/retry-tool', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        // Send necessary info for backend to retry
        tool_call_id: toolResponse.tool_call_id,
        execution_id: toolResponse.execution_id,
        name: toolResponse.name,
        arguments: toolResponse.arguments
      })
    });

    if (!response.ok) {
       // Try to get error detail from response
       let detail = 'Retry request failed';
       try {
           const errorData = await response.json();
           detail = errorData.detail || `Retry failed with status: ${response.status}`;
       } catch {
            detail = `Retry failed with status: ${response.status}`;
       }
       throw new Error(detail);
    }

    const result = await response.json(); // Assuming backend returns { result: ... }

    // Update the tool response on success
    toolResponse.result = result.result; // Adjust based on actual backend response structure
    toolResponse.status = 'completed';
    // Reset retry count on success? Optional, depends on desired behavior.
    // toolResponse.retryCount = 0;

  } catch (error: unknown) {
    DEBUG && console.error('[ChatInterface] Tool retry failed:', error);

    // Safely access error message
    let errorMessage = 'Unknown error during retry';
    if (error instanceof Error) {
        errorMessage = error.message || errorMessage;
    } else if (typeof error === 'string') {
        errorMessage = error;
    }

    toolResponse.result = `Retry attempt ${toolResponse.retryCount} failed: ${errorMessage}`;
    toolResponse.status = 'error';
    // *** FIX: REMOVED double increment of retryCount here ***
  }
};
</script>

<template>
  <div class="flex flex-col h-full">
    <!-- Chat Messages -->
    <div ref="messageContainer" class="flex-1 overflow-y-auto p-4 space-y-4">
      <template v-for="(message, messageIndex) in messages" :key="messageIndex">
        <!-- User Message -->
        <div v-if="message.role === 'user'" 
             class="flex justify-end">
          <div class="bg-blue-600 text-white rounded-lg px-4 py-2 max-w-3xl">
            {{ message.content }}
          </div>
        </div>

        <!-- Error Message -->
        <div v-else-if="message.role === 'error'"
             class="flex justify-center">
          <div class="bg-red-100 text-red-700 rounded-lg px-4 py-2">
            {{ message.content }}
          </div>
        </div>

        <!-- Assistant Message -->
        <div v-else class="flex flex-col space-y-2">

          <!-- *** MOVED INDICATOR BLOCK (NOW FIRST) *** -->
          <div v-if="messageIndex === messages.length - 1 && message.role === 'assistant'"
               class="flex items-center justify-start pl-0 p-2 text-sm text-gray-500 h-8"> <!-- Alignment with bubble start -->
            <!-- Standard Loading Dots -->
            <div v-if="isLoading && !activeToolCallInfo" class="flex items-center space-x-1">
              <div class="animate-bounce">●</div>
              <div class="animate-bounce delay-100">●</div>
              <div class="animate-bounce delay-200">●</div>
            </div>
            <!-- Animated Tool Call Indicator -->
            <div v-else-if="activeToolCallInfo" class="flex items-center space-x-1.5">
               <!-- Icon -->
               <template v-if="activeToolCallInfo.icon === 'calculator'">
                   <CalculatorIcon class="h-4 w-4 text-gray-400" />
               </template>
               <template v-else-if="activeToolCallInfo.icon === 'weather'">
                   <CloudIcon class="h-4 w-4 text-gray-400" />
               </template>
               <!-- Text with Character Animation -->
               <span class="character-highlight-text">
                   <span v-for="(char, index) in splitRunningText(activeToolCallInfo.name)" :key="index" :style="{ animationDelay: `${index * 0.08}s` }">
                       {{ char === ' ' ? '&nbsp;' : char }}
                   </span>
               </span>
            </div>
          </div>
          <!-- *** END MOVED INDICATOR BLOCK *** -->

          <!-- Assistant Text Content (Main) -->
          <!-- Renders below the indicator if content exists -->
          <div v-if="message.content" class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
            <div v-html="getMarkedContent(message.content)" class="prose"></div>
          </div>

          <!-- *** NEW: Inline Tool Accordion Area (Concept 1) *** -->
          <div v-if="messageIndex === messages.length - 1 && message.role === 'assistant' && groupedToolResponses.length > 0"
               class="pl-4 pt-2 space-y-1.5">

            <template v-for="group in groupedToolResponses" :key="group.id">
               <!-- Add left border for sub-agents -->
              <div :class="[
                  'bg-white border border-gray-200 rounded-md overflow-hidden text-sm',
                  { 'border-l-2 border-purple-300': group.type === 'sub_agent' }
              ]">
                <!-- Tool/Sub-Agent Chip / Accordion Trigger -->
                <div
                  @click="toggleToolResult(group.id)"
                  class="flex items-center justify-between px-3 py-1.5 hover:bg-gray-50 transition-colors duration-150 cursor-pointer"
                >
                   <div class="flex items-center space-x-1.5">
                     <component :is="expandedTools[group.id] ? ChevronDownIcon : ChevronRightIcon" class="h-3.5 w-3.5 text-gray-400"></component>
                     <!-- *** ADDED ICON HERE *** -->
                     <template v-if="group.type === 'sub_agent'"> <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="w-4 h-4 text-purple-600"><path fill-rule="evenodd" d="M15.988 3.012A2.25 2.25 0 0 1 18 5.25v7.5A2.25 2.25 0 0 1 15.75 15h-3.865a.75.75 0 0 1-.53-.22l-1-1a.75.75 0 0 0-.53-.22H6.75A2.25 2.25 0 0 1 4.5 11.25v-6A2.25 2.25 0 0 1 6.75 3h9.238Zm-5.73 9.99a.75.75 0 0 0 1.06 0l1.75-1.75a.75.75 0 1 0-1.06-1.06l-1.22 1.22V7.5a.75.75 0 0 0-1.5 0v3.94l-1.22-1.22a.75.75 0 0 0-1.06 1.06l1.75 1.75Z" clip-rule="evenodd" /><path d="M3 5.25A2.25 2.25 0 0 1 5.25 3h9.5A2.25 2.25 0 0 1 17 5.25v7.5A2.25 2.25 0 0 1 14.75 15h-9.5A2.25 2.25 0 0 1 3 12.75v-7.5Z" /></svg> </template>
                     <template v-else-if="group.icon === 'calculator'"> <CalculatorIcon class="h-4 w-4 text-gray-500" /> </template>
                     <template v-else-if="group.icon === 'weather'"> <CloudIcon class="h-4 w-4 text-gray-500" /> </template>
                     <template v-else> <span class="h-4 w-4 text-gray-500">?</span> <!-- Placeholder --> </template>
                     <!-- *** END ICON *** -->
                    <span class="font-medium text-gray-700">{{ group.name }}</span>
                    <span v-if="group.type === 'tool' && group.count > 1" class="text-xs text-gray-500">({{ group.count }} calls)</span>
                    <span v-if="group.type === 'sub_agent'" class="text-xs text-purple-600">(Sub-Agent)</span>
                  </div>

                   <!-- Status Indicator -->
                  <span :class="['text-xs px-1.5 py-0.5 rounded-full flex items-center space-x-1', // Added flex/space
                      group.status === 'error' ? 'bg-red-100 text-red-700' :
                      group.status === 'processing' ? 'bg-yellow-100 text-yellow-700' : // Removed pulse here
                      group.status === 'mixed' ? 'bg-orange-100 text-orange-700' : // Removed pulse here
                      'bg-green-100 text-green-700'
                  ]">
                     <!-- Add Icons to Status -->
                     <template v-if="group.status === 'processing' || group.status === 'mixed'">
                         <ArrowPathIcon class="h-3 w-3 animate-spin" />
                     </template>
                     <template v-else-if="group.status === 'error'">
                         <XCircleIcon class="h-3.5 w-3.5" />
                     </template>
                     <span> <!-- Wrap text in span -->
                       {{ group.status === 'processing' ? 'Running' : group.status === 'error' ? 'Error' : group.status === 'mixed' ? 'Mixed' : 'Done' }}
                     </span>
                  </span>
                </div>

                <!-- Expanded Accordion Content -->
                <Transition name="accordion">
                  <div v-if="expandedTools[group.id]"
                       class="border-t border-gray-200 p-3 space-y-3 bg-gray-50/50">

                     <!-- === Render TOOL GROUP Details === -->
                     <template v-if="group.type === 'tool'">
                        <template v-for="(call, callIndex) in group.calls" :key="call.tool_call_id || `${group.id}_call_${callIndex}`">
                          <div class="border-b border-gray-100 last:border-b-0 pb-2 last:pb-0">
                             <!-- Call Index -->
                             <!-- ... -->
                             <!-- Arguments with Copy Button -->
                             <div v-if="call.arguments" class="mb-2">
                               <h6 class="text-xs font-semibold text-gray-500 mb-0.5">Arguments:</h6>
                               <div class="relative group/copy"> <!-- Added relative and group -->
                                 <pre class="text-xs text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1.5 rounded border border-gray-100 pr-6">{{ prettyPrint(call.arguments) }}</pre> <!-- Added padding-right -->
                                 <button @click="copyToClipboard(prettyPrint(call.arguments))"
                                         title="Copy arguments"
                                         class="absolute top-1 right-1 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity"> <!-- Style copy button -->
                                   <ClipboardDocumentIcon class="h-3.5 w-3.5"/>
                                 </button>
                               </div>
                             </div>
                             <!-- Result/Error with Copy Button -->
                             <div v-if="call.status && call.status !== 'processing'">
                                  <h6 class="text-xs font-semibold mb-0.5" :class="call.status === 'error' ? 'text-red-600' : 'text-gray-600'">
                                      {{ call.status === 'error' ? 'Error:' : 'Result:' }}
                                  </h6>
                                  <div class="relative group/copy"> <!-- Added relative and group -->
                                    <pre :class="['text-xs overflow-x-auto whitespace-pre-wrap break-words p-1.5 rounded border pr-6', call.status === 'error' ? 'text-red-600 bg-red-50 border-red-100' : 'text-gray-600 bg-white border-gray-100']">{{ prettyPrint(call.result) }}</pre> <!-- Added padding-right -->
                                    <button @click="copyToClipboard(prettyPrint(call.result))"
                                            title="Copy result"
                                            class="absolute top-1 right-1 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity"> <!-- Style copy button -->
                                       <ClipboardDocumentIcon class="h-3.5 w-3.5"/>
                                    </button>
                                  </div>
                                  <!-- Retry Button -->
                                  <!-- ... -->
                                  <!-- Max Retries Span -->
                                  <!-- ... -->
                             </div>
                             <!-- ... -->
                          </div>
                        </template>
                     </template>

                     <!-- === Render SUB-AGENT Details (Timeline) === -->
                     <template v-else-if="group.type === 'sub_agent' && group.subAgentCall?.tool_call_id">
                         <!-- ... Sub-Agent header ... -->
                         <template v-if="subAgentTimelines[group.subAgentCall.tool_call_id] && subAgentTimelines[group.subAgentCall.tool_call_id].length > 0">
                            <!-- ... Sub-Agent Final Status/Error ... -->
                           <template v-for="timelineEvent in subAgentTimelines[group.subAgentCall.tool_call_id]" :key="timelineEvent.id">
                               <!-- Thought Block -->
                               <div v-if="timelineEvent.type === 'thought'" class="prose prose-sm text-xs my-1 p-1.5 bg-purple-50 border border-purple-100 rounded max-w-none">
                                   <div v-html="getMarkedContent(timelineEvent.data.content)"></div>
                               </div>
                               <!-- Render Nested Tool Call Block -->
                               <div v-else-if="timelineEvent.type === 'tool'" class="ml-2 border-l-2 border-blue-200 pl-2 py-1 my-1 bg-blue-50 rounded text-xs">
                                   <!-- Nested Header -->
                                   <!-- ... -->
                                   <!-- Nested Arguments with Copy Button -->
                                   <div v-if="timelineEvent.data.arguments" class="mb-1">
                                      <h6 class="text-xs font-semibold text-gray-500 mb-0.5">Arguments:</h6>
                                       <div class="relative group/copy">
                                         <pre class="text-xs text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1 rounded border border-gray-100 pr-6">{{ prettyPrint(timelineEvent.data.arguments) }}</pre>
                                         <button @click="copyToClipboard(prettyPrint(timelineEvent.data.arguments))"
                                                 title="Copy arguments"
                                                 class="absolute top-1 right-1 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity">
                                           <ClipboardDocumentIcon class="h-3 w-3"/>
                                         </button>
                                       </div>
                                   </div>
                                   <!-- Nested Result/Error with Copy Button -->
                                   <div v-if="timelineEvent.data.status !== 'processing'">
                                       <h6 :class="['text-xs overflow-x-auto whitespace-pre-wrap break-words p-1.5 rounded border pr-6', timelineEvent.data.status === 'error' ? 'text-red-600 bg-red-50 border-red-100' : 'text-gray-600 bg-white border-gray-100']">{{ prettyPrint(timelineEvent.data.result) }}</h6>
                                       <button @click="copyToClipboard(prettyPrint(timelineEvent.data.result))"
                                                 title="Copy result"
                                                 class="absolute top-1 right-1 text-gray-400 hover:text-gray-600 bg-white/80 hover:bg-gray-100 p-0.5 rounded opacity-0 group-hover/copy:opacity-100 transition-opacity">
                                             <ClipboardDocumentIcon class="h-3 w-3"/>
                                       </button>
                                   </div>
                               </div>
                           </template>
                         </template>
                         <!-- ... No timeline events message ... -->
                     </template>
                  </div>
                </Transition>
              </div>
            </template>
          </div>
        </div>
      </template>
    </div>

    <!-- Message Input -->
    <div class="border-t p-4">
      <div class="flex space-x-4">
        <input
          v-model="newMessage"
          @keyup.enter="debouncedSubmit?.()"
          type="text"
          placeholder="Type your message..."
          class="flex-1 rounded-lg border border-gray-300 px-4 py-2 focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
        <button
          @click="debouncedSubmit?.()"
          :disabled="isLoading || !newMessage.trim()"
          class="bg-blue-600 text-white rounded-lg px-4 py-2 hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          <PaperAirplaneIcon class="h-5 w-5" />
        </button>
      </div>
    </div>
  </div>
</template>

<style>
.prose {
  max-width: none;
}

.prose pre {
  background-color: #f8f9fa;
  padding: 1rem;
  border-radius: 0.5rem;
  margin: 1rem 0;
  overflow-x: auto;
  white-space: pre-wrap;
  word-wrap: break-word;
}

.prose code {
  background-color: #f3f4f6;
  padding: 0.2rem 0.4rem;
  border-radius: 0.25rem;
  white-space: pre-wrap;
  word-wrap: break-word;
}

/* Add these new styles */
.overflow-x-auto {
  max-width: 100%;
  scrollbar-width: thin;
  scrollbar-color: rgba(156, 163, 175, 0.5) transparent;
}

.overflow-x-auto::-webkit-scrollbar {
  height: 6px;
}

.overflow-x-auto::-webkit-scrollbar-track {
  background: transparent;
}

.overflow-x-auto::-webkit-scrollbar-thumb {
  background-color: rgba(156, 163, 175, 0.5);
  border-radius: 3px;
}

.whitespace-pre-wrap {
  white-space: pre-wrap;
}

.break-words {
  word-wrap: break-word;
}

.animated-thinking-indicator {
  position: relative;
  overflow: hidden;
  /* Add some padding so the highlight doesn't touch the text edges */
  padding: 2px 4px;
  border-radius: 4px;
  white-space: nowrap;
}

.animated-thinking-indicator::after {
  content: '';
  position: absolute;
  top: 0;
  left: -100%; /* Start off-screen left */
  width: 100%;
  height: 100%;
  background: linear-gradient(
    90deg,
    transparent,
    rgba(209, 213, 219, 0.6), /* Light gray highlight, adjust opacity */
    transparent
  );
  animation: sweep 1.8s linear infinite; /* Adjust duration for speed */
}

@keyframes sweep {
  0% {
    left: -100%;
  }
  50% {
    left: 100%;
  }
  100% {
     left: 100%; /* Hold at end briefly before looping */
  }
}

/* Style for the loading container */
.h-8 { /* Give the container a fixed height to prevent layout shifts */
  height: 2rem;
}

/* -- Character Highlight Animation -- */
.character-highlight-text {
  display: inline-block; /* Ensure spans flow correctly */
  white-space: pre; /* Preserve spaces */
}

.character-highlight-text span {
  display: inline-block; /* Needed for animation */
  opacity: 0.6; /* Start slightly dimmed */
  animation: characterFade 1.5s infinite alternate;
  animation-fill-mode: both; /* Keep state at end of animation */
}

@keyframes characterFade {
  0%, 100% { /* Hold at start/end */
    opacity: 0.6;
  }
  50% { /* Highlight state */
    opacity: 1;
    /* Optional: slight color change */
    /* color: #3b82f6; */
  }
}

/* -- Accordion Transition -- */
.accordion-enter-active,
.accordion-leave-active {
  transition: all 0.3s ease-out;
  max-height: 500px; /* Adjust max-height if needed */
  overflow: hidden;
}

.accordion-enter-from,
.accordion-leave-to {
  opacity: 0;
  max-height: 0;
  padding-top: 0;
  padding-bottom: 0;
  margin-top: 0;
  margin-bottom: 0;
   /* Ensure borders collapse too if needed */
   border-top-width: 0;
   border-bottom-width: 0;
}

.accordion-enter-to,
.accordion-leave-from {
  opacity: 1;
  max-height: 500px; /* Should match enter-active */
}
</style> 