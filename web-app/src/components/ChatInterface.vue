<script setup lang="ts">
import { ref, reactive, watch, nextTick } from 'vue'
import { marked } from 'marked'
import hljs from 'highlight.js'
import { PaperAirplaneIcon, ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/solid'
import type { StreamChunk, ToolResponse as ApiToolResponse, AgentResponse, ExecutionContext } from '@/types/api'
import { useToolStore } from '@/stores/tools'

interface DisplayToolResponse extends ApiToolResponse {
  parent_tool_call_id?: string | null;
  sub_agent_context?: string | null;
  status?: 'processing' | 'completed' | 'error';
  accumulatedContent?: string;
  execution_context?: ExecutionContext | null;
  nestedToolResponses?: DisplayToolResponse[];
  tool_call_id?: string | null;
  arguments?: any;
}

interface Message {
  role: 'user' | 'assistant' | 'error'
  content: string
  toolResponses?: DisplayToolResponse[]
}

interface ToolResultState {
  [key: string]: boolean;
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

const activeToolCallName = ref<string | null>(null);
const lastIndicatorUpdateTime = ref<number>(0); // Tracks when the indicator text *actually* changed
const pendingIndicatorTimeoutId = ref<ReturnType<typeof setTimeout> | null>(null); // Stores ID of pending timer
const MIN_INDICATOR_DISPLAY_MS = 1000; // Minimum time (1 second) - adjust as needed
const hasFinalContentStarted = ref(false); // Track if final response has started

const getMarkedContent = (content: string) => {
  try {
    return marked(content)
  } catch (e) {
    console.error('Error rendering markdown:', e)
    return `<p>Error rendering content.</p>`
  }
}

const updateMessageContent = (message: Message, newContent: string) => {
  message.content = newContent
  messages.value = [...messages.value]
}

const updateSubAgentContent = (message: Message, chunk: StreamChunk) => {
  const parentId = chunk.execution_context?.parent_tool_call_id; // The sub-agent's call_id
  const content = chunk.content;

  if (!parentId || !content) return;

  // Ensure timeline exists - it SHOULD exist if placeholder was added correctly
  if (!subAgentTimelines[parentId]) {
      // This case might still happen if chunks arrive out of order, buffer defensively
      if (!subAgentContentBuffer[parentId]) subAgentContentBuffer[parentId] = "";
      subAgentContentBuffer[parentId] += content;
      console.warn(`Buffered sub-agent content for parent ${parentId} - timeline STILL not found.`);
      return;
  }

  const timeline = subAgentTimelines[parentId];
  const lastEvent = timeline.length > 0 ? timeline[timeline.length - 1] : null;

  // Append to existing thought or create new one
  if (lastEvent && lastEvent.type === 'thought') {
      lastEvent.data.content += content;
  } else {
      const thoughtBlockId = `${parentId}_thought_${Date.now()}_${Math.random().toString(36).substring(2, 7)}`;
      timeline.push({
          type: 'thought',
          data: { content: content },
          id: thoughtBlockId
      });
      // console.log(`Started new thought block ${thoughtBlockId} for ${parentId}`); // Can be noisy
  }

  messages.value = [...messages.value]; // Trigger reactivity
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

      messages.value = [...messages.value]; // Trigger reactivity

  } else {
      console.warn(`updateToolResponse: Received ${chunk.type} for unknown tool_call_id: ${toolCallId}`);
  }
};

const addToolCallPlaceholder = (
  message: Message,
  chunk: StreamChunk
) => {
  if (!message.toolResponses) message.toolResponses = [];
  const context = chunk.execution_context;
  // Use execution_call_id for the placeholder's primary ID if it's available and makes sense
  // Fall back to tool_call_id if needed (e.g., for direct tool calls without exec id)
  // **Correction**: The placeholder ID *must* match what `updateToolResponse` expects later.
  // `updateToolResponse` uses `chunk.tool_call_id` from the `tool_end`/`error` chunk.
  // The `tool_start` chunk *should* have the same `tool_call_id`.
  // Let's stick to `context.tool_call_id` for consistency.
  const placeholderId = context?.tool_call_id;
  const toolName = context?.tool_name;
  const parentId = context?.parent_tool_call_id; // The ID of the parent (e.g., the sub-agent call) if this is nested
  const callableType = context?.callable_type; // 'tool' or 'sub_agent'
  const toolArguments = chunk.arguments;

  if (!placeholderId || !toolName || !context) {
    console.warn("Cannot add placeholder: Missing call_id, name, or context", chunk);
    return;
  }

  // Check if placeholder already exists using tool_call_id
  const existingPlaceholder = message.toolResponses.find(tr => tr.tool_call_id === placeholderId);
  if (existingPlaceholder) {
    return;
  }

  // Check if this is a nested tool call (it has a parentId)
  const isNestedTool = !!parentId;

  console.log(`Adding placeholder for ${toolName} (ID: ${placeholderId}), Type: ${callableType}, Nested: ${isNestedTool}, Args:`, toolArguments);

  const newPlaceholder: DisplayToolResponse = reactive({
    name: toolName,
    tool_call_id: placeholderId,
    call_id: context.execution_call_id ?? '',
    arguments: toolArguments,
    result: 'Processing...',
    status: 'processing',
    execution_context: context,
    accumulatedContent: (callableType === 'sub_agent' ? "" : undefined),
    nestedToolResponses: (callableType === 'sub_agent' ? [] : undefined),
  });


  // --- Timeline / Placement Logic ---

  if (isNestedTool) {
     // It's a nested tool, add it to the parent's timeline
    if (!subAgentTimelines[parentId]) {
      subAgentTimelines[parentId] = [];
       console.warn(`Timeline for parent ${parentId} not found when adding nested tool ${placeholderId}. Initializing.`);
    }
    subAgentTimelines[parentId].push({
      type: 'tool',
       data: newPlaceholder, // Add the reactive placeholder object
       id: placeholderId // Use placeholderId as unique key within timeline
     });
     console.log(`Added NESTED tool placeholder ${placeholderId} to timeline for parent ${parentId}`);
     // Also, add to the main toolResponses list so updateToolResponse can find it later
     message.toolResponses.push(newPlaceholder);

  } else {
     // It's a top-level tool or sub-agent call initiated by the master agent
     message.toolResponses.push(newPlaceholder);
     console.log(`Added TOP-LEVEL placeholder ${placeholderId}`);

     // If it's a sub-agent, initialize its timeline structure
     if (callableType === 'sub_agent') {
        if (!subAgentTimelines[placeholderId]) {
            subAgentTimelines[placeholderId] = [];
            console.log(`Initialized timeline for sub-agent ${placeholderId}`);

            // Apply any buffered content *now* that the timeline exists
             if (subAgentContentBuffer[placeholderId]) {
               const bufferedContent = subAgentContentBuffer[placeholderId];
               console.log(`Applying ${bufferedContent.length} chars buffer to new sub-agent ${placeholderId} timeline`);
               // Add buffered content as the first thought block
                const thoughtBlockId = `${placeholderId}_thought_buffered_${Date.now()}`;
                subAgentTimelines[placeholderId].push({
                    type: 'thought',
                    data: { content: bufferedContent },
                    id: thoughtBlockId
                });
               delete subAgentContentBuffer[placeholderId];
             }
        }
     }
  }
  // --- End Timeline Logic ---

  messages.value = [...messages.value]; // Trigger reactivity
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
    console.error('Error pretty printing:', e)
    return '[Error displaying result]'
  }
}

const setIndicator = (newName: string | null) => {
  // Clear any pending *clear* operation if one exists
  if (pendingIndicatorTimeoutId.value) {
    clearTimeout(pendingIndicatorTimeoutId.value);
    pendingIndicatorTimeoutId.value = null;
  }

  if (newName) {
    // --- Setting a new tool name: Update immediately ---
    activeToolCallName.value = newName;
    lastIndicatorUpdateTime.value = Date.now(); // Record time of change
    // console.log(`Indicator SET immediately: ${newName}`); // For debugging
  } else {
    // --- Clearing the indicator: Use a small delay to prevent flicker ---
    // This happens when the first final content chunk arrives or the stream ends.
    const delay = 50; // ms - Short delay before removing the indicator text. Adjust if needed.

    pendingIndicatorTimeoutId.value = setTimeout(() => {
      // Only clear if a new tool hasn't been set in the meantime
      if (activeToolCallName.value !== null) { // Ensure it still needs clearing
            activeToolCallName.value = null;
            lastIndicatorUpdateTime.value = Date.now(); // Record time of clear
            // console.log(`Indicator CLEARED after delay.`); // For debugging
      }
      pendingIndicatorTimeoutId.value = null;
    }, delay);
  }
};

const handleSubmit = async () => {
  if (!newMessage.value.trim() || isLoading.value) return

  const userMessageContent = newMessage.value
  messages.value.push({
    role: 'user',
    content: userMessageContent
  })
  newMessage.value = ''
  isLoading.value = true

  try {
    const response = await fetch('/api/agent', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        message: userMessageContent,
        history: messages.value.slice(0, -1).map(msg => ({
          role: msg.role,
          content: msg.content,
          // Send back tool calls for history (Optional, backend might rebuild)
        })),
        stream: toolStore.streamingEnabled,
        enabled_tools: toolStore.getSelectedTools()
      })
    })

    if (!response.ok) {
        const errorData = await response.json().catch(() => ({ detail: 'Failed to fetch response' }))
        throw new Error(errorData.detail || `HTTP error! status: ${response.status}`)
    }

    if (toolStore.streamingEnabled) {
      const assistantMessage: Message = reactive({
        role: 'assistant',
        content: '',
        toolResponses: []
      })
      messages.value.push(assistantMessage)
      hasFinalContentStarted.value = false;
      // No need to call setIndicator(null) here, isLoading handles initial state
      
      const reader = response.body?.getReader()
      if (!reader) throw new Error('Response body is null')
      
      const decoder = new TextDecoder()
      
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        
        const chunkText = decoder.decode(value, { stream: true }) // Use stream: true for better multi-byte char handling
        const lines = chunkText.split('\n').filter(line => line.trim().startsWith('data:'))
        
        for (const line of lines) {
          try {
            const jsonData = line.substring(5).trim();
            if (!jsonData) continue;

            const data = JSON.parse(jsonData) as StreamChunk;
            // console.log('Processing chunk:', data); // Can be very noisy

            const context = data.execution_context;

            // Route chunks based on type and context
            if (data.type === 'content') {
                 if (context?.parent_tool_call_id) {
                updateSubAgentContent(assistantMessage, data);
              } else {
                     // This is final Master Agent content
                     if (!hasFinalContentStarted.value) {
                         // --- First chunk of final content: Clear indicator ---
                         setIndicator(null);
                         hasFinalContentStarted.value = true;
                     }
                     assistantMessage.content += data.content || "";
              }
            } else if (data.type === 'tool_start') {
              addToolCallPlaceholder(assistantMessage, data);
              // --- Tool start: Set indicator immediately ---
              if (data.name) {
                setIndicator(data.name); // This will now update immediately
              }
            } else if (data.type === 'tool_end' || data.type === 'error') {
              updateToolResponse(assistantMessage, data);
              // No change needed here - we don't clear the indicator on tool_end,
              // allowing the next tool_start or final content to handle it.
            } else if (data.type === 'stream_end') {
              console.log('Stream ended.');
              // Fallback clear if stream ends before final content
              if (!hasFinalContentStarted.value) {
                setIndicator(null);
              }
            } else if (data.type === 'stream_start') {
              // Already handled
            } else {
                 console.warn("Received unknown chunk type:", data);
            }

          } catch (e) {
            console.error('Error parsing stream chunk:', e, 'Raw line:', line);
             messages.value.push({ role: 'error', content: `Error parsing message stream.` });
             // Potentially break or handle recovery here
             setIndicator(null); // Clear indicator on parse error
          }
        }
        if (done) break; // Exit while loop cleanly
      }
       // Final cleanup clear if loop finishes unexpectedly
       if (!hasFinalContentStarted.value && activeToolCallName.value) {
           setIndicator(null);
      }
    } else {
       // Non-streaming response handling (remains the same)
      const data: AgentResponse = await response.json()
      messages.value.push({
        role: 'assistant',
        content: data.content,
         toolResponses: data.tool_results?.map(tr => ({...tr, status: tr.error ? 'error' : 'completed'} as DisplayToolResponse)) || [] // Ensure status is set
      })
       setIndicator(null); // Clear indicator for non-streaming
    }
  } catch (error: any) {
    console.error('Error submitting message:', error)
    messages.value.push({
      role: 'error',
      content: error.message || 'An error occurred while processing your request.'
    })
    setIndicator(null); // Clear indicator on fetch error
  } finally {
    isLoading.value = false
  }
}
</script>

<template>
  <div class="flex flex-col h-full">
    <!-- Chat Messages -->
    <div class="flex-1 overflow-y-auto p-4 space-y-4">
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
          <!-- Show only for the *last* assistant message -->
          <div v-if="messageIndex === messages.length - 1 && message.role === 'assistant'"
               class="flex items-center justify-start pl-0 p-2 text-sm text-gray-500 h-8"> <!-- Alignment with bubble start -->
            <!-- Standard Loading Dots -->
            <div v-if="isLoading && !activeToolCallName" class="flex items-center space-x-1">
              <div class="animate-bounce">●</div>
              <div class="animate-bounce delay-100">●</div>
              <div class="animate-bounce delay-200">●</div>
            </div>
            <!-- Animated Tool Call Indicator -->
            <div v-else-if="activeToolCallName" class="animated-thinking-indicator">
              Running {{ activeToolCallName }}...
            </div>
          </div>
          <!-- *** END MOVED INDICATOR BLOCK *** -->

          <!-- Assistant Text Content (Main) -->
          <!-- Renders below the indicator if content exists -->
          <div v-if="message.content" class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
            <div v-html="getMarkedContent(message.content)" class="prose"></div>
          </div>

          <!-- Tool Results Area -->
          <!-- Renders below the indicator and text content if tool responses exist -->
          <div v-if="message.toolResponses && message.toolResponses.length > 0"
               class="ml-4 space-y-2">
            <div class="text-sm text-gray-500 italic">Tools used:</div>

            <!-- Loop through TOP-LEVEL tool calls -->
            <!-- Key binding using topLevelResult.tool_call_id which is the LLM's ID -->
            <template v-for="topLevelResult in message.toolResponses.filter(tr => !tr.execution_context?.parent_tool_call_id)" :key="topLevelResult.tool_call_id">
              <div class="bg-gray-50 border border-gray-200 rounded-lg overflow-hidden">
                <!-- Top-Level Tool Header -->
                <!-- Use tool_call_id for toggling -->
                <div
                  @click="toggleToolResult(topLevelResult.tool_call_id ?? '')"
                  class="w-full px-4 py-2 flex items-center justify-between hover:bg-gray-100 transition-colors duration-150 cursor-pointer"
                >
                   <div class="flex items-center space-x-2">
                    <component
                      :is="expandedTools[topLevelResult.tool_call_id || ''] ? ChevronDownIcon : ChevronRightIcon"
                      class="h-4 w-4 text-gray-500"
                    ></component>
                    <span class="font-medium text-sm text-gray-700">{{ topLevelResult.name }}</span>
                    <span v-if="topLevelResult.execution_context?.callable_type === 'sub_agent'" class="text-xs text-purple-600">(Sub-Agent)</span>
                    <span v-else-if="topLevelResult.execution_context?.callable_type === 'tool'" class="text-xs text-green-600">(Tool)</span>
                  </div>
                   <span :class="['text-xs', topLevelResult.status === 'error' ? 'text-red-500' : 'text-gray-500']">
                       {{ topLevelResult.status === 'processing' ? 'Processing...' : (topLevelResult.status === 'error' ? 'Error' : 'Completed') }}
                   </span>
                </div>

                <!-- Expanded View -->
                <!-- Use tool_call_id for toggling -->
                <div v-if="expandedTools[topLevelResult.tool_call_id || '']" 
                     class="border-t border-gray-200 p-4 space-y-3">

                   <!-- Display Arguments & Final Result/Error for Top-Level TOOL Calls -->
                   <template v-if="topLevelResult.execution_context?.callable_type === 'tool'">
                       <!-- Display Top-Level Tool Arguments -->
                       <div v-if="topLevelResult.arguments" class="mb-3">
                         <h5 class="text-xs font-semibold text-gray-500 mb-1">Arguments:</h5>
                         <pre class="text-sm text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-2 rounded border border-gray-100">{{ prettyPrint(topLevelResult.arguments) }}</pre>
                       </div>
                       <!-- Display Top-Level Tool Result/Error -->
                       <div v-if="topLevelResult.status !== 'processing'">
                            <h5 class="text-xs font-semibold mb-1" :class="topLevelResult.status === 'error' ? 'text-red-600' : 'text-gray-600'">
                                {{ topLevelResult.status === 'error' ? 'Error:' : 'Result:' }}
                            </h5>
                            <pre class="text-sm overflow-x-auto whitespace-pre-wrap break-words p-2 rounded border"
                                 :class="topLevelResult.status === 'error'
                                     ? 'text-red-600 bg-red-50 border-red-100'
                                     : 'text-gray-600 bg-white border-gray-100'">{{ prettyPrint(topLevelResult.result) }}</pre>
                   </div>
                   </template>

                   <!-- Display Final Result/Error/Completion for Top-Level SUB-AGENT Calls -->
                   <template v-if="topLevelResult.execution_context?.callable_type === 'sub_agent'">
                   <!-- Sub-Agent Error -->
                       <div v-if="topLevelResult.status === 'error'">
                         <h4 class="text-xs font-semibold text-red-600 mb-1">Sub-Agent Error:</h4>
                         <pre class="text-sm text-red-600 overflow-x-auto whitespace-pre-wrap break-words bg-red-50 p-2 rounded border border-red-100">{{ prettyPrint(topLevelResult.result) }}</pre>
                   </div>
                   <!-- Sub-Agent Completion Message -->
                       <div v-if="topLevelResult.status === 'completed'" class="text-xs text-green-600 italic pt-2">
                         Sub-agent call completed.
                       </div>
                   </template>

                   <!-- *** Timeline Loop (Only for Sub-Agents) *** -->
                   <template v-if="topLevelResult.tool_call_id && topLevelResult.execution_context?.callable_type === 'sub_agent'">
                       <template v-if="subAgentTimelines[topLevelResult.tool_call_id]">
                           <template v-for="timelineEvent in subAgentTimelines[topLevelResult.tool_call_id]" :key="timelineEvent.id">
                               <!-- *** DEBUG LOG HERE *** -->
                               <!-- {{ console.log(`Timeline Event (${timelineEvent.id}): Type=${timelineEvent.type}, Data=`, timelineEvent.data) }} -->
                               <!-- Render Thought Block -->
                               <div v-if="timelineEvent.type === 'thought'" class="prose prose-sm text-sm my-2 p-2 bg-purple-50 border border-purple-100 rounded max-w-none">
                                   <div v-html="getMarkedContent(timelineEvent.data.content)"></div>
                               </div>
                       <!-- Render Nested Tool Call Block -->
                               <div v-else-if="timelineEvent.type === 'tool'" class="ml-4 border-l-2 border-blue-200 pl-3 pt-2 pb-1 mb-2 bg-blue-50 rounded">
                            <div class="flex items-center justify-between mb-1">
                                <div class="flex items-center space-x-2">
                                    <span class="font-medium text-xs text-blue-700">{{ timelineEvent.data.name }}</span>
                                    <span class="text-xs text-green-600">(Tool)</span>
                                </div>
                                <span :class="['text-xs', timelineEvent.data.status === 'error' ? 'text-red-500' : 'text-gray-500']">
                                    {{ timelineEvent.data.status === 'processing' ? 'Processing...' : (timelineEvent.data.status === 'error' ? 'Error' : 'Completed') }}
                                </span>
                            </div>
                                   <!-- Display Nested Tool Arguments -->
                                   <div v-if="timelineEvent.data.arguments" class="mt-1 mb-2">
                                      <h5 class="text-xs font-semibold text-gray-500 mb-1">Arguments:</h5>
                                      <pre class="text-xs text-gray-500 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1 rounded border border-gray-100">{{ prettyPrint(timelineEvent.data.arguments) }}</pre>
                                   </div>
                                   <!-- Display Nested Tool Result/Error -->
                            <div v-if="timelineEvent.data.status !== 'processing'">
                                        <h5 class="text-xs font-semibold text-gray-500 mb-1" :class="{'text-red-500': timelineEvent.data.status === 'error'}">
                                           {{ timelineEvent.data.status === 'error' ? 'Error:' : 'Result:' }}
                                        </h5>
                                        <pre class="text-xs text-gray-500 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1 rounded border border-gray-100" :class="{'text-red-600 bg-red-50 border-red-100': timelineEvent.data.status === 'error'}">{{ prettyPrint(timelineEvent.data.result) }}</pre>
                            </div>
                       </div>
                           </template>
                       </template>
                       <!-- Only show timeline missing message if it *should* exist -->
                       <div v-else class="text-xs text-gray-400 italic"> (Timeline data not available for {{ topLevelResult.tool_call_id }}) </div> <!-- Debugging line -->
                   </template>

                </div>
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
          @keyup.enter="handleSubmit"
          type="text"
          placeholder="Type your message..."
          class="flex-1 rounded-lg border border-gray-300 px-4 py-2 focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
        <button
          @click="handleSubmit"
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
</style> 