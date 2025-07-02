import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { Tool } from '@/types/api/request-response'
import { getTools } from '@/services/api'

export const useToolStore = defineStore('tools', () => {
  const tools = ref<Tool[]>([])
  const selectedTools = ref<Set<string>>(new Set())
  const isLoading = ref(false)
  const streamingEnabled = ref(true)  // Default to true

  // Capability override settings - Initialize to false to explicitly disable by default
  // When user hasn't made a choice, we should default to disabled for safety
  // Users can explicitly enable features they want
  const enableRetrieval = ref<boolean>(false)
  const enablePlanning = ref<boolean>(false)
  const enableReasoning = ref<boolean>(false)
  const enableReflection = ref<boolean>(false)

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

  function getCapabilityOverrides() {
    // Always send explicit boolean values, not null
    return {
      enable_retrieval: enableRetrieval.value,
      enable_planning: enablePlanning.value,
      enable_reasoning: enableReasoning.value,
      enable_reflection: enableReflection.value
    }
  }

  return {
    tools,
    selectedTools,
    isLoading,
    streamingEnabled,
    enableRetrieval,
    enablePlanning,
    enableReasoning,
    enableReflection,
    fetchTools,
    getSelectedTools,
    getCapabilityOverrides
  }
}) 