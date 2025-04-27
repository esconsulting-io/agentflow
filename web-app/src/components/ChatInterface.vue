<script setup lang="ts">
import { ref } from 'vue'
import { marked } from 'marked'
import hljs from 'highlight.js'
import { PaperAirplaneIcon, ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/solid'
import { sendMessage } from '@/services/api'
import type { ToolResult } from '@/types/api'
import { useToolStore } from '@/stores/tools'

interface Message {
  role: 'user' | 'assistant' | 'error'
  content: string
  toolResults?: ToolResult[]
}

interface StreamChunk {
  type: 'content' | 'tool_start' | 'tool_end' | 'error' | 'stream_end'
  content?: string
  data?: string
  tool?: string
  tool_call_id?: string
  result?: any
}

interface ToolResultState {
  [key: string]: boolean;
}

const messages = ref<Message[]>([])
const newMessage = ref('')
const isLoading = ref(false)
const error = ref<string | null>(null)
const toolStore = useToolStore()
const expandedTools = ref<ToolResultState>({})

// Add a computed property for marked content
const getMarkedContent = (content: string) => {
  return marked(content)
}

// Add a function to force Vue to recognize content updates
const updateMessageContent = (message: Message, newContent: string) => {
  message.content = newContent
  // Force Vue to recognize the change by creating a new array reference
  messages.value = [...messages.value]
}

marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    code(code, language) {
      if (language && hljs.getLanguage(language)) {
        try {
          return hljs.highlight(code, { language }).value
        } catch (err) {}
      }
      return hljs.highlightAuto(code).value
    }
  }
})

const handleError = (error: Error) => {
  messages.value.push({
    role: 'error',
    content: error.message || 'An unexpected error occurred'
  })
}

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
  return JSON.stringify(result, null, 2)
}

const handleSubmit = async () => {
  if (!newMessage.value.trim() || isLoading.value) return

  const userMessage = newMessage.value
  messages.value.push({
    role: 'user',
    content: userMessage
  })
  newMessage.value = ''
  isLoading.value = true
  error.value = null

  try {
    const response = await fetch('/api/agent', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        message: userMessage,
        history: messages.value.slice(0, -1),
        stream: toolStore.streamingEnabled,
        enabled_tools: toolStore.getSelectedTools()
      })
    })
    
    if (toolStore.streamingEnabled) {
      const assistantMessage: Message = {
        role: 'assistant',
        content: '',
        toolResults: []
      }
      messages.value.push(assistantMessage)
      
      const reader = response.body?.getReader()
      if (!reader) throw new Error('Response body is null')
      
      const decoder = new TextDecoder()
      let accumulatedContent = ''
      
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        
        const chunk = decoder.decode(value)
        const lines = chunk.split('\n').filter(line => line.trim())
        
        for (const line of lines) {
          try {
            // Remove the "data: " prefix if it exists before parsing
            const jsonData = line.startsWith('data: ') ? line.substring(5).trim() : line.trim();
            // Ensure we don't parse empty lines that might result from splitting
            if (!jsonData) continue; 
            
            const data = JSON.parse(jsonData) as StreamChunk
            console.log('Received chunk:', data)
            
            switch (data.type) {
              case 'content':
                if (data.data) {
                  accumulatedContent += data.data
                  updateMessageContent(assistantMessage, accumulatedContent)
                  console.log('Updated content:', accumulatedContent)
                }
                break
                
              case 'tool_start':
                if (data.tool && data.tool_call_id) {
                  if (!assistantMessage.toolResults) {
                    assistantMessage.toolResults = []
                  }
                  // Check if we already have a tool result with this ID
                  const existingToolResult = assistantMessage.toolResults.find(
                    r => r.tool === data.tool && r.tool_call_id === data.tool_call_id
                  )
                  if (!existingToolResult) {
                    assistantMessage.toolResults.push({
                      tool: data.tool,
                      tool_call_id: data.tool_call_id,
                      result: 'Processing...'
                    })
                  }
                }
                break
                
              case 'tool_end':
                if (data.tool && data.tool_call_id && data.result) {
                  const toolResults = assistantMessage.toolResults || []
                  const toolResult = toolResults.find(
                    r => r.tool === data.tool && r.tool_call_id === data.tool_call_id
                  )
                  if (toolResult) {
                    toolResult.result = data.result
                    // Force Vue to recognize the change
                    assistantMessage.toolResults = [...toolResults]
                  }
                }
                break
                
              case 'error':
                console.error('Stream error:', data.content)
                break
                
              case 'stream_end':
                console.log('Stream ended.')
                break
            }
          } catch (e) {
            // Add the problematic line to the error message for easier debugging
            console.error('Error parsing stream chunk:', e, 'Raw line:', line);
          }
        }
      }
    } else {
      // Handle non-streaming response
      const data = await response.json()
      messages.value.push({
        role: 'assistant',
        content: data.content,
        toolResults: data.toolResults || []
      })
    }
  } catch (error) {
    console.error('Error:', error)
    messages.value.push({
      role: 'assistant',
      content: 'An error occurred while processing your request.',
      toolResults: []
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
          <div v-if="message.content || (message.toolResults && message.toolResults.length > 0)" 
               class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
            <div v-if="message.content" v-html="getMarkedContent(message.content)" class="prose"></div>
          </div>
          
          <!-- Tool Results -->
          <div v-if="message.toolResults && message.toolResults.length > 0" 
               class="ml-4 space-y-2">
            <div class="text-sm text-gray-500 italic">Tools used:</div>
            <div v-for="(result, toolIndex) in message.toolResults" 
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
                  <span class="font-medium text-sm text-gray-700">{{ result.tool }}</span>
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