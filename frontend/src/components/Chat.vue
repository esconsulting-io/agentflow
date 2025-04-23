<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useChatStore } from '../stores/chatStore'
import type { HistoryMessage } from '../types'

interface ToolResult {
  tool: string;
  result: any;
  error?: boolean;
}

interface Message {
  role: 'user' | 'assistant';
  content: string;
  tool_results?: ToolResult[];
}

const chatStore = useChatStore()
// Use storeToRefs to maintain reactivity
const { messages, isLoading } = storeToRefs(chatStore)
const messageInput = ref('')
const isProcessing = ref(false)

onMounted(() => {
  console.log('Chat mounted, current messages:', messages.value)
})

async function sendMessage() {
  if (!messageInput.value.trim() || isProcessing.value) return
  
  isProcessing.value = true
  chatStore.setLoading(true)
  
  // Add user message to store
  chatStore.addMessage({
    role: 'user',
    content: messageInput.value
  })
  
  try {
    const response = await fetch('/api/agent', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        message: messageInput.value,
        history: messages.value
      })
    })
    
    const data = await response.json()
    
    // Add assistant response to store
    chatStore.addMessage(data)
    
  } catch (error) {
    console.error('Error sending message:', error)
    chatStore.addMessage({
      role: 'system',
      content: 'Error processing message. Please try again.'
    })
  } finally {
    isProcessing.value = false
    chatStore.setLoading(false)
    messageInput.value = ''
  }
}

function clearChat() {
  chatStore.clearMessages()
}
</script>

<template>
  <div class="chat-container">
    <div class="messages-container">
      <div v-for="(message, index) in messages" :key="index" class="message" :class="message.role">
        <div class="content">{{ message.content }}</div>
        <div v-if="message.tool_results" class="tool-results">
          <div v-for="tool_result in message.tool_results" :key="tool_result.tool" class="tool-result">
            <div class="tool-header">
              <span class="tool-name">{{ tool_result.tool }}</span>
              <span v-if="(tool_result as ToolResult).error" class="error-badge">Error</span>
            </div>
            <div :class="{ 'error-result': (tool_result as ToolResult).error }" class="result-content">
              {{ typeof tool_result.result === 'object' ? JSON.stringify(tool_result.result, null, 2) : tool_result.result }}
            </div>
          </div>
        </div>
      </div>
    </div>
    
    <div class="input-container">
      <input
        v-model="messageInput"
        @keyup.enter="sendMessage"
        :disabled="isProcessing"
        placeholder="Type your message..."
      />
      <button @click="sendMessage" :disabled="isProcessing">
        {{ isProcessing ? 'Sending...' : 'Send' }}
      </button>
      <button @click="clearChat" class="clear-button">Clear Chat</button>
    </div>
  </div>
</template>

<style scoped>
.chat-container {
  padding: 20px;
  height: 100vh;
  display: flex;
  flex-direction: column;
}

.messages-container {
  flex-grow: 1;
  overflow-y: auto;
  margin-bottom: 20px;
  padding: 10px;
}

.message {
  margin-bottom: 15px;
  padding: 10px;
  border-radius: 8px;
  max-width: 80%;
}

.message.user {
  background-color: #e3f2fd;
  margin-left: auto;
}

.message.assistant {
  background-color: #f5f5f5;
  margin-right: auto;
}

.message.system {
  background-color: #ffebee;
  margin: 10px auto;
}

.tool-results {
  margin-top: 12px;
  padding: 12px;
  background-color: #f8f9fa;
  border-radius: 6px;
  border: 1px solid #e9ecef;
}

.tool-result {
  margin-bottom: 12px;
  &:last-child {
    margin-bottom: 0;
  }
}

.tool-header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.tool-name {
  font-weight: 600;
  color: #1976d2;
  font-size: 0.9rem;
}

.error-badge {
  background-color: #dc3545;
  color: white;
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 0.8rem;
}

.result-content {
  background-color: white;
  padding: 8px;
  border-radius: 4px;
  border: 1px solid #dee2e6;
  font-family: monospace;
  white-space: pre-wrap;
  word-break: break-word;
  
  &.error {
    background-color: #fff5f5;
    border-color: #dc3545;
    color: #dc3545;
  }
  
  pre {
    margin: 0;
    font-size: 0.9rem;
  }
}

.input-container {
  display: flex;
  gap: 10px;
  padding: 10px;
  background-color: white;
  border-top: 1px solid #eee;
}

input {
  flex-grow: 1;
  padding: 12px;
  border: 1px solid #ddd;
  border-radius: 4px;
  font-size: 14px;
}

input:focus {
  outline: none;
  border-color: #4CAF50;
}

button {
  padding: 8px 16px;
  background-color: #4CAF50;
  color: white;
  border: none;
  border-radius: 4px;
  cursor: pointer;
  font-size: 14px;
  transition: background-color 0.2s;
}

button:hover:not(:disabled) {
  background-color: #45a049;
}

button:disabled {
  background-color: #cccccc;
  cursor: not-allowed;
}

.clear-button {
  background-color: #ff4444;
}

.clear-button:hover {
  background-color: #ff3333;
}
</style> 