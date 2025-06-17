<script setup lang="ts">
import { ref, onMounted } from 'vue'
import type { Tool } from '@/types/api/request-response'
import { getTools } from '@/services/api'

const tools = ref<Tool[]>([])
const selectedTools = ref<Set<string>>(new Set())
const isLoading = ref(true)

onMounted(async () => {
  try {
    tools.value = await getTools()
    // Select all tools by default
    selectedTools.value = new Set(tools.value.map(t => t.name))
  } catch (error) {
    console.error('Failed to fetch tools:', error)
  } finally {
    isLoading.value = false
  }
})

defineExpose({
  getSelectedTools: () => Array.from(selectedTools.value)
})
</script>

<template>
  <div class="border-t border-b py-2">
    <div class="flex items-center justify-between px-4 py-2">
      <h3 class="text-sm font-medium text-gray-700">Available Tools</h3>
      <span class="text-xs text-gray-500">{{ selectedTools.size }} selected</span>
    </div>
    <div class="px-4 space-y-2" v-if="!isLoading">
      <div v-for="tool in tools" :key="tool.name" class="flex items-start space-x-2">
        <input
          type="checkbox"
          :id="tool.name"
          :value="tool.name"
          v-model="selectedTools"
          class="mt-1 rounded text-blue-600"
        />
        <label :for="tool.name" class="text-sm">
          <div class="font-medium text-gray-700">{{ tool.name }}</div>
          <div class="text-gray-500">{{ tool.description }}</div>
        </label>
      </div>
    </div>
    <div v-else class="px-4 py-2 text-sm text-gray-500">
      Loading available tools...
    </div>
  </div>
</template> 