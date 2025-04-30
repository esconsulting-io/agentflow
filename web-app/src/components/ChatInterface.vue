<script setup lang="ts">
import { ref, computed } from 'vue'
import { marked } from 'marked'
import hljs from 'highlight.js'
import { PaperAirplaneIcon, ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/solid'
import type { StreamChunk, ToolResponse, ToolCall, AgentResponse } from '@/types/api'
import { useToolStore } from '@/stores/tools'

interface Message {
  role: 'user' | 'assistant' | 'error'
  content: string
  toolResponses?: ToolResponse[]
}

interface ToolResultState {
  [key: string]: boolean;
}

const messages = ref<Message[]>([])
const newMessage = ref('')
const isLoading = ref(false)
const toolStore = useToolStore()
const expandedTools = ref<ToolResultState>({})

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

const updateToolResponse = (message: Message, toolResponse: ToolResponse) => {
  if (!message.toolResponses) {
    message.toolResponses = []
  }
  const index = message.toolResponses.findIndex(tr => tr.call_id === toolResponse.call_id)
  if (index !== -1) {
    message.toolResponses[index] = toolResponse
  } else {
    message.toolResponses.push(toolResponse)
  }
  messages.value = [...messages.value]
}

const addToolCallPlaceholder = (message: Message, toolCall: ToolCall) => {
  if (!message.toolResponses) {
    message.toolResponses = []
  }
  if (!message.toolResponses.some(tr => tr.call_id === toolCall.id)) {
    message.toolResponses.push({
      name: toolCall.function.name,
      call_id: toolCall.id,
      result: 'Processing...',
    })
    messages.value = [...messages.value]
  }
}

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

const toggleToolResult = (messageIndex: number, toolIndex: number) => {
  const key = `${messageIndex}-${toolIndex}`
  expandedTools.value[key] = !expandedTools.value[key]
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
      let accumulatedContent = ''
      
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        
        const chunkText = decoder.decode(value)
        const lines = chunkText.split('\n').filter(line => line.trim().startsWith('data:'))
        
        for (const line of lines) {
          try {
            const jsonData = line.substring(5).trim();
            if (!jsonData) continue; 
            
            const data = JSON.parse(jsonData) as StreamChunk
            console.log('Received chunk:', data)
            
            let handledByType = false; // Flag to track if chunk was handled by type
            switch (data.type) {
              case 'content': 
                if (data.content && data.role === 'assistant') {
                  accumulatedContent += data.content
                  updateMessageContent(assistantMessage, accumulatedContent)
                  handledByType = true;
                }
                break
                
              case 'tool_start':
                if (data.tool_calls) {
                  data.tool_calls.forEach(toolCall => {
                    addToolCallPlaceholder(assistantMessage, toolCall)
                  })
                  handledByType = true;
                }
                break
                
              case 'tool_end':
                if (data.role === 'tool' && data.name && data.tool_call_id && data.content) {
                  let parsedResult: any;
                  try {
                      parsedResult = JSON.parse(data.content);
                  } catch (e) {
                      console.warn(`Tool result for ${data.name} not valid JSON, using raw content:`, data.content);
                      parsedResult = data.content;
                  }
                  const toolResponse: ToolResponse = {
                    name: data.name,
                    call_id: data.tool_call_id,
                    result: parsedResult,
                  }
                  updateToolResponse(assistantMessage, toolResponse)
                  handledByType = true;
                }
                break
                
              case 'error':
                console.error('Stream error chunk:', data.error)
                messages.value.push({
                  role: 'error',
                  content: data.error?.message || 'An unknown stream error occurred'
                })
                handledByType = true;
                break
                
              case 'stream_end':
                console.log('Stream ended.')
                handledByType = true;
                break
            }

            // Handle assistant content chunks that might lack a 'type' field
            if (!handledByType && data.role === 'assistant' && data.content) {
                accumulatedContent += data.content
                updateMessageContent(assistantMessage, accumulatedContent)
            }

          } catch (e) {
            console.error('Error parsing stream chunk:', e, 'Raw line:', line);
             messages.value.push({ // Add parse error message to UI
                role: 'error',
                content: `Error parsing message stream. See console for details.`
             });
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
          <!-- Only show content div if we have content -->
          <div v-if="message.content || (message.toolResponses && message.toolResponses.length > 0)" 
               class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
            <div v-if="message.content" v-html="getMarkedContent(message.content)" class="prose"></div>
          </div>
          
          <!-- Tool Results -->
          <div v-if="message.toolResponses && message.toolResponses.length > 0" 
               class="ml-4 space-y-2">
            <div class="text-sm text-gray-500 italic">Tools used:</div>
            <div v-for="(result, toolIndex) in message.toolResponses" 
                 :key="toolIndex"
                 class="bg-gray-50 border border-gray-200 rounded-lg overflow-hidden">
              <!-- Tool Header -->
              <div 
                @click="toggleToolResult(messageIndex, toolIndex)"
                class="w-full px-4 py-2 flex items-center justify-between hover:bg-gray-100 transition-colors duration-150 cursor-pointer"
              >
                <div class="flex items-center space-x-2">
                  <component 
                    :is="expandedTools[`${messageIndex}-${toolIndex}`] ? ChevronDownIcon : ChevronRightIcon"
                    class="h-4 w-4 text-gray-500"
                  />
                  <span class="font-medium text-sm text-gray-700">{{ result.name }}</span>
                </div>
                <span class="text-xs text-gray-500">Function call</span>
              </div>
              
              <!-- Tool Content -->
              <div v-if="expandedTools[`${messageIndex}-${toolIndex}`]"
                   class="border-t border-gray-200">
                <pre class="p-4 text-sm text-gray-600 overflow-x-auto whitespace-pre-wrap break-words bg-gray-50">{{ prettyPrint(result.result) }}</pre>
              </div>
            </div>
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