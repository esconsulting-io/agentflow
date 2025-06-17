import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { Tool } from '@/types/api/request-response'
import { getTools } from '@/services/api'

export const useToolStore = defineStore('tools', () => {
  const tools = ref<Tool[]>([])
  const selectedTools = ref<Set<string>>(new Set())
  const isLoading = ref(false)
  const streamingEnabled = ref(true)  // Default to true

  async function fetchTools() {
    isLoading.value = true
    try {
      tools.value = await getTools()
      // Select all tools by default
      selectedTools.value = new Set(tools.value.map(t => t.name))
    } catch (error) {
      console.error('Failed to fetch tools:', error)
    } finally {
      isLoading.value = false
    }
  }

  function getSelectedTools() {
    return Array.from(selectedTools.value)
  }

  return {
    tools,
    selectedTools,
    isLoading,
    streamingEnabled,
    fetchTools,
    getSelectedTools
  }
}) 