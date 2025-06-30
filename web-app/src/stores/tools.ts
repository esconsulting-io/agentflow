import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { Tool } from '@/types/api/request-response'
import { getTools } from '@/services/api'

export const useToolStore = defineStore('tools', () => {
  const tools = ref<Tool[]>([])
  const selectedTools = ref<Set<string>>(new Set())
  const isLoading = ref(false)
  const streamingEnabled = ref(true)  // Default to true

  // Capability override settings (null means use agent defaults)
  const enableRetrieval = ref<boolean | null>(null)
  const enablePlanning = ref<boolean | null>(null)
  const enableReasoning = ref<boolean | null>(null)
  const enableReflection = ref<boolean | null>(null)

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