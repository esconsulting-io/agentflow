<script setup lang="ts">
import { onMounted } from 'vue'
import { useToolStore } from '@/stores/tools'

const toolStore = useToolStore()

onMounted(() => {
  toolStore.fetchTools()
})
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-semibold text-gray-900 mb-6">Available Tools</h1>
    
    <div class="bg-white rounded-lg shadow">
      <div class="p-4 border-b">
        <div class="flex items-center justify-between">
          <span class="text-sm font-medium text-gray-700">{{ toolStore.tools.length }} tools available</span>
          <span class="text-sm text-gray-500">{{ toolStore.selectedTools.size }} selected</span>
        </div>
      </div>

      <div class="divide-y">
        <div v-if="toolStore.isLoading" class="p-4 text-gray-500">
          Loading tools...
        </div>
        
        <div v-else v-for="tool in toolStore.tools" :key="tool.name" class="p-4">
          <div class="flex items-start space-x-3">
            <input
              type="checkbox"
              :id="tool.name"
              :value="tool.name"
              v-model="toolStore.selectedTools"
              class="mt-1 rounded text-blue-600"
            />
            <label :for="tool.name" class="flex-1">
              <div class="font-medium text-gray-900">{{ tool.name }}</div>
              <div class="text-sm text-gray-500 mt-1">{{ tool.description }}</div>
              <pre v-if="tool.inputSchema" class="mt-2 text-xs bg-gray-50 p-2 rounded">
                {{ JSON.stringify(tool.inputSchema, null, 2) }}
              </pre>
            </label>
          </div>
        </div>
      </div>
    </div>
  </div>
</template> 