<script setup lang="ts">
import { ref } from 'vue'
import { marked } from 'marked'
import hljs from 'highlight.js'
import { PaperAirplaneIcon } from '@heroicons/vue/24/solid'
import { sendMessage } from '@/services/api'
import type { ToolResult } from '@/types/api'
import { useToolStore } from '@/stores/tools'

interface Message {
  role: 'user' | 'assistant' | 'error'
  content: string
  toolResults?: ToolResult[]
}

const messages = ref<Message[]>([])
const newMessage = ref('')
const isLoading = ref(false)
const error = ref<string | null>(null)
const toolStore = useToolStore()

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
    const response = await sendMessage({
      message: userMessage,
      enabled_tools: toolStore.getSelectedTools(),
      history: messages.value
        .filter(m => m.role === 'user' || m.role === 'assistant')  // Only include user and assistant messages
        .map(m => ({
          role: m.role as 'user' | 'assistant',
          content: m.content
        }))
    })
    
    console.log('Received response:', response)  // Debug log
    
    if (!response.response) {
      throw new Error('Received empty response from server')
    }
    
    messages.value.push({
      role: 'assistant',
      content: response.response || 'No response content available',  // Fallback content
      toolResults: response.tool_results || []
    })
  } catch (err) {
    console.error('Error in handleSubmit:', err)  // Debug log
    handleError(err instanceof Error ? err : new Error('Failed to send message'))
  } finally {
    isLoading.value = false
  }
}
</script>

<template>
  <div class="flex flex-col h-full">
    <!-- Chat Messages -->
    <div class="flex-1 overflow-y-auto p-4 space-y-4">
      <template v-for="(message, index) in messages" :key="index">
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
          <div class="bg-gray-100 rounded-lg px-4 py-2 max-w-3xl">
            <div v-if="message.content" v-html="marked(message.content)" class="prose"></div>
            <div v-else class="text-gray-500 italic">No response content available</div>
          </div>
          
          <!-- Tool Results -->
          <div v-if="message.toolResults && message.toolResults.length > 0" 
               class="ml-4 space-y-2">
            <div class="text-sm text-gray-500 italic">Tools used:</div>
            <div v-for="(result, idx) in message.toolResults" 
                 :key="idx"
                 class="bg-gray-50 border border-gray-200 rounded p-2">
              <div class="font-medium text-sm text-gray-600">
                {{ result.tool }}
              </div>
              <pre class="mt-1 text-sm text-gray-400">{{ JSON.stringify(result.result, null, 2) }}</pre>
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
}

.prose code {
  background-color: #f3f4f6;
  padding: 0.2rem 0.4rem;
  border-radius: 0.25rem;
  font-size: 0.875em;
}
</style> 