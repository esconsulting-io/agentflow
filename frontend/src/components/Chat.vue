<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useChatStore } from '../stores/chatStore'
import type { HistoryMessage } from '../types'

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
          <div v-for="(result, idx) in message.tool_results" :key="idx" class="tool-result">
            <div class="tool-name">{{ result.tool }}</div>
            <div class="result">{{ result.result }}</div>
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
  margin-top: 10px;
  padding: 8px;
  background-color: #f8f9fa;
  border-radius: 4px;
}

.tool-name {
  font-weight: bold;
  margin-bottom: 4px;
  color: #1976d2;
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