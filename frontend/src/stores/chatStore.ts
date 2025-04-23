import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import type { HistoryMessage } from '../types'

const STORAGE_KEY = 'chat-history'

export const useChatStore = defineStore('chat', () => {
  // Initialize state from localStorage
  const initialMessages = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
  const messages = ref<HistoryMessage[]>(initialMessages)
  const isLoading = ref(false)

  // Watch for changes to messages and save to localStorage
  watch(
    messages,
    (newMessages) => {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(newMessages))
    },
    { deep: true }
  )

  function addMessage(message: HistoryMessage) {
    messages.value.push(message)
  }

  function setMessages(newMessages: HistoryMessage[]) {
    messages.value = newMessages
  }

  function clearMessages() {
    messages.value = []
  }

  function setLoading(status: boolean) {
    isLoading.value = status
  }

  return {
    messages,
    isLoading,
    addMessage,
    setMessages,
    clearMessages,
    setLoading
  }
}) 