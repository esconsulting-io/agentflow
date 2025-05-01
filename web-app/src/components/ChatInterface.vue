<script setup lang="ts">
import { ref, reactive, watch } from 'vue'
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
const subAgentContentBuffer = reactive<Record<string, string>>({});

// Structure to hold processed timeline events for each sub-agent call
const subAgentTimelines = reactive<Record<string, Array<{ type: 'thought' | 'tool'; data: any; id: string }>>>({});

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
  const parentId = chunk.execution_context?.parent_tool_call_id;
  const content = chunk.content;

  if (!parentId || !content) return; // Basic check

  // --- Timeline Logic ---
  if (!subAgentTimelines[parentId]) {
      // If timeline doesn't exist, we might be getting content before the parent tool_start
      // Buffer it using the original buffer logic (or handle differently if needed)
      if (!subAgentContentBuffer[parentId]) subAgentContentBuffer[parentId] = "";
      subAgentContentBuffer[parentId] += content;
      console.warn(`Buffered sub-agent content for parent ${parentId} as timeline not found yet.`);
      return; // Don't proceed further until placeholder creates the timeline
  }

  const timeline = subAgentTimelines[parentId];
  const lastEvent = timeline.length > 0 ? timeline[timeline.length - 1] : null;

  if (lastEvent && lastEvent.type === 'thought') {
      // Append to the existing thought block
      lastEvent.data.content += content;
       // console.log(`Appended content to existing thought block for ${parentId}`);
  } else {
      // Start a new thought block
      // Create a unique ID for the new thought block
      const thoughtBlockId = `${parentId}_thought_${Date.now()}_${Math.random().toString(36).substring(2, 7)}`;
      timeline.push({
          type: 'thought',
          data: { content: content }, // Store content in a nested object
          id: thoughtBlockId // Assign unique ID
      });
      console.log(`Started new thought block ${thoughtBlockId} for ${parentId}`);
  }
  // --- End Timeline Logic ---

   // We still need to update the parent's accumulatedContent for the overall display
   // IF that display is still being used (e.g., for non-expanded view summary?)
   // If not, this part can be removed. Let's keep it for now.
   const parentTool = message.toolResponses?.find(tr => tr.call_id === parentId);
   if (parentTool) {
       if (parentTool.accumulatedContent === undefined || parentTool.accumulatedContent === null) {
          parentTool.accumulatedContent = "";
       }
        if (subAgentContentBuffer[parentId]) { // Apply buffer if parentTool just appeared
            parentTool.accumulatedContent += subAgentContentBuffer[parentId];
            delete subAgentContentBuffer[parentId];
        }
       parentTool.accumulatedContent += content;
   }


  messages.value = [...messages.value]; // Trigger reactivity
};

const updateToolResponse = (message: Message, chunk: StreamChunk) => {
  const toolCallId = chunk.tool_call_id;
  if (!message.toolResponses || !toolCallId) return;

  // Find the original toolResponse object to update its reactive properties
  const toolResponse = message.toolResponses.find(tr => tr.call_id === toolCallId);

  if (toolResponse) {
      console.log(`updateToolResponse: Found tool ${toolCallId}. Updating status/result.`);
      let parsedResult: any;
      let status: 'completed' | 'error' = 'completed';

      if (chunk.type === 'error' && chunk.error) {
        parsedResult = chunk.error;
        status = 'error';
        console.warn(`Received error chunk for tool ${toolResponse.name} (ID: ${toolCallId})`, parsedResult);
      } else if (chunk.content) {
        try {
          parsedResult = JSON.parse(chunk.content);
          if (typeof parsedResult === 'object' && parsedResult !== null && parsedResult.error) {
            status = 'error';
            console.warn(`Tool ${toolResponse.name} (ID: ${toolCallId}) result content indicates error`, parsedResult);
            parsedResult = parsedResult.error;
          } else if (toolResponse.execution_context?.callable_type === 'sub_agent') {
            parsedResult = parsedResult?.result ?? parsedResult;
          }
        } catch (e) {
          parsedResult = chunk.content;
          console.warn(`Tool result for ${toolResponse.name} (ID: ${toolCallId}) not valid JSON, using raw content.`, parsedResult);
        }
      } else {
        parsedResult = '[No result content provided]';
      }

      // Update the reactive properties of the existing toolResponse object
      toolResponse.result = parsedResult;
      toolResponse.status = status;

      console.log(`Updated tool response for ${toolResponse.name} (ID: ${toolCallId}), Status: ${status}`);

      // --- Timeline Logic ---
      // No need to update the timeline structure here,
      // as it holds a reference to the reactive toolResponse object,
      // which has now been updated. The template iterating the timeline
      // will see the changes automatically.
      // --- End Timeline Logic ---

      messages.value = [...messages.value]; // Trigger reactivity for the main list if needed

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
  const toolCallId = context?.tool_call_id;
  const toolName = context?.tool_name;
  const parentId = context?.parent_tool_call_id; // Needed for timeline

  if (!toolCallId || !toolName || !context) {
    console.warn("Cannot add placeholder: Missing call_id, name, or context", chunk);
    return;
  }

  if (message.toolResponses.some(tr => tr.call_id === toolCallId)) {
    // console.log(`Placeholder for ${toolName} (ID: ${toolCallId}) already exists.`); // Can be noisy
    return;
  }

  console.log(`Adding placeholder for ${toolName} (ID: ${toolCallId}), Context:`, context);

  let initialContent = "";
  // Apply buffer only if it's a sub-agent placeholder itself
  if (context.callable_type === 'sub_agent' && subAgentContentBuffer[toolCallId]) {
    initialContent = subAgentContentBuffer[toolCallId];
    console.log(`Applying ${initialContent.length} chars buffer to new sub-agent ${toolCallId}`);
    delete subAgentContentBuffer[toolCallId];
  }

  const newPlaceholder: DisplayToolResponse = {
    name: toolName,
    call_id: toolCallId,
    result: 'Processing...',
    status: 'processing',
    execution_context: context,
    accumulatedContent: (context.callable_type === 'sub_agent' ? initialContent : undefined),
  };

  message.toolResponses.push(newPlaceholder);

  // --- Timeline Logic ---
  // If this is a NESTED tool call, add it to the parent's timeline
  if (parentId && context.callable_type === 'tool') {
    if (!subAgentTimelines[parentId]) {
      subAgentTimelines[parentId] = [];
    }
    // Add the placeholder to the timeline
    subAgentTimelines[parentId].push({
      type: 'tool',
      data: newPlaceholder, // Store the reactive tool response object
      id: toolCallId // Use toolCallId as the unique key for this timeline entry
    });
    console.log(`Added tool placeholder ${toolCallId} to timeline for ${parentId}`);
  }
  // --- End Timeline Logic ---

  messages.value = [...messages.value];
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
      const assistantMessage: Message = {
        role: 'assistant',
        content: '',
        toolResponses: []
      }
      messages.value.push(assistantMessage)
      
      const reader = response.body?.getReader()
      if (!reader) throw new Error('Response body is null')
      
      const decoder = new TextDecoder()
      
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        
        const chunkText = decoder.decode(value)
        const lines = chunkText.split('\n').filter(line => line.trim().startsWith('data:'))
        
        for (const line of lines) {
          try {
            const jsonData = line.substring(5).trim();
            if (!jsonData) continue;

            const data = JSON.parse(jsonData) as StreamChunk;
            console.log('Processing chunk:', data);

            const context = data.execution_context;

            if (data.type === 'content' && data.content) {
              if (context && context.agent_name === 'MasterAgent') {
                updateMessageContent(assistantMessage, assistantMessage.content + data.content);
              } else if (context?.parent_tool_call_id) {
                updateSubAgentContent(assistantMessage, data);
              } else {
                console.warn("Received content chunk without clear origin:", data);
              }
            } else if (data.type === 'tool_start') {
              addToolCallPlaceholder(assistantMessage, data);
            } else if (data.type === 'tool_end' || data.type === 'error') {
              updateToolResponse(assistantMessage, data);
            } else if (data.type === 'stream_end') {
              console.log('Stream ended.');
            }

          } catch (e) {
            console.error('Error parsing stream chunk:', e, 'Raw line:', line);
             messages.value.push({ role: 'error', content: `Error parsing message stream.` });
          }
        }
      }
    } else {
      const data: AgentResponse = await response.json()
      messages.value.push({
        role: 'assistant',
        content: data.content,
        toolResponses: data.tool_results || [] 
      })
    }
  } catch (error: any) {
    console.error('Error submitting message:', error)
    messages.value.push({
      role: 'error',
      content: error.message || 'An error occurred while processing your request.'
    })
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
          <!-- Assistant Text Content (Main) -->
          <div v-if="message.content" class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
            <div v-html="getMarkedContent(message.content)" class="prose"></div>
          </div>

          <!-- Tool Results Area -->
          <div v-if="message.toolResponses && message.toolResponses.length > 0"
               class="ml-4 space-y-2">
            <div class="text-sm text-gray-500 italic">Tools used:</div>

            <!-- Loop through TOP-LEVEL tool calls (check context for parent info) -->
            <template v-for="topLevelResult in message.toolResponses.filter(tr => !tr.execution_context?.parent_tool_call_id)" :key="topLevelResult.call_id">
              <div class="bg-gray-50 border border-gray-200 rounded-lg overflow-hidden">
                <!-- Top-Level Tool Header -->
                <div
                  @click="toggleToolResult(topLevelResult.call_id)"
                  class="w-full px-4 py-2 flex items-center justify-between hover:bg-gray-100 transition-colors duration-150 cursor-pointer"
                >
                   <div class="flex items-center space-x-2">
                    <component
                      :is="expandedTools[topLevelResult.call_id] ? ChevronDownIcon : ChevronRightIcon"
                      class="h-4 w-4 text-gray-500"
                    />
                    <span class="font-medium text-sm text-gray-700">{{ topLevelResult.name }}</span>
                    <!-- Use context to display type -->
                    <span v-if="topLevelResult.execution_context?.callable_type === 'sub_agent'" class="text-xs text-purple-600">(Sub-Agent)</span>
                    <span v-else-if="topLevelResult.execution_context?.callable_type === 'tool'" class="text-xs text-green-600">(Tool)</span>
                  </div>
                   <span :class="['text-xs', topLevelResult.status === 'error' ? 'text-red-500' : 'text-gray-500']">
                       {{ topLevelResult.status === 'processing' ? 'Processing...' : (topLevelResult.status === 'error' ? 'Error' : 'Completed') }}
                   </span>
                </div>

                <!-- Expanded View -->
                <div v-if="expandedTools[topLevelResult.call_id]"
                     class="border-t border-gray-200 p-4 space-y-3">

                   <!-- Display Final Result/Error for Top-Level Call -->
                   <!-- Regular Tool Result -->
                   <div v-if="topLevelResult.status !== 'processing' && topLevelResult.execution_context?.callable_type === 'tool'">
                         <h4 class="text-xs font-semibold text-gray-600 mb-1">Result:</h4>
                         <pre class="text-sm text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-2 rounded border border-gray-100">{{ prettyPrint(topLevelResult.result) }}</pre>
                   </div>
                   <!-- Sub-Agent Error -->
                   <div v-if="topLevelResult.status === 'error' && topLevelResult.execution_context?.callable_type === 'sub_agent'">
                         <h4 class="text-xs font-semibold text-red-600 mb-1">Sub-Agent Error:</h4>
                         <pre class="text-sm text-red-600 overflow-x-auto whitespace-pre-wrap break-words bg-red-50 p-2 rounded border border-red-100">{{ prettyPrint(topLevelResult.result) }}</pre>
                   </div>
                   <!-- Sub-Agent Completion Message -->
                   <div v-if="topLevelResult.status === 'completed' && topLevelResult.execution_context?.callable_type === 'sub_agent'" class="text-xs text-green-600 italic pt-2">
                         Sub-agent call completed.
                         <!-- The final result is now part of the "Sub-Agent Thinking" block above -->
                         <!-- <pre v-if="topLevelResult.result" class="text-sm text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-white p-2 rounded border border-gray-100 mt-1">{{ prettyPrint(topLevelResult.result) }}</pre> -->
                   </div>

                   <!-- *** NEW Timeline Loop *** -->
                   <template v-for="timelineEvent in subAgentTimelines[topLevelResult.call_id]" :key="timelineEvent.id">

                       <!-- Render Combined Sub-Agent Thought Block -->
                       <div v-if="timelineEvent.type === 'thought'"
                            class="prose prose-sm text-sm my-2 p-2 bg-purple-50 border border-purple-100 rounded max-w-none">
                            <div v-html="getMarkedContent(timelineEvent.data.content)"></div>
                       </div>

                       <!-- Render Nested Tool Call Block -->
                       <div v-else-if="timelineEvent.type === 'tool'"
                            class="ml-4 border-l-2 border-blue-200 pl-3 pt-2 pb-1 mb-2 bg-blue-50 rounded">
                            <!-- Nested Tool Header -->
                            <div class="flex items-center justify-between mb-1">
                                <div class="flex items-center space-x-2">
                                    <span class="font-medium text-xs text-blue-700">{{ timelineEvent.data.name }}</span>
                                    <span class="text-xs text-green-600">(Tool)</span>
                                </div>
                                <span :class="['text-xs', timelineEvent.data.status === 'error' ? 'text-red-500' : 'text-gray-500']">
                                    {{ timelineEvent.data.status === 'processing' ? 'Processing...' : (timelineEvent.data.status === 'error' ? 'Error' : 'Completed') }}
                                </span>
                            </div>
                            <!-- Nested Tool Result/Error -->
                            <div v-if="timelineEvent.data.status !== 'processing'">
                                 <pre class="text-xs text-gray-500 overflow-x-auto whitespace-pre-wrap break-words bg-white p-1 rounded border border-gray-100">{{ prettyPrint(timelineEvent.data.result) }}</pre>
                            </div>
                       </div>
                   </template>

                </div>
              </div>
            </template>
          </div>
        </div>
      </template>

      <!-- Loading Indicator -->
      <div v-if="isLoading" class="flex items-center space-x-2 text-gray-500">
        <div class="animate-bounce">●</div>
        <div class="animate-bounce delay-100">●</div>
        <div class="animate-bounce delay-200">●</div>
      </div>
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
</style> 