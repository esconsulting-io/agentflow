<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { ChevronDownIcon, ChevronRightIcon, MagnifyingGlassIcon } from '@heroicons/vue/24/solid'

interface Tool {
  name: string
  description: string
  inputSchema: Record<string, any>
  tags?: string[]
  group?: string
}

const tools = ref<Tool[]>([])
const selectedTools = ref<Set<string>>(new Set())
const isLoading = ref(true)
const expandedTools = ref<Set<string>>(new Set())
const searchQuery = ref('')

const toggleTool = (toolName: string) => {
  if (expandedTools.value.has(toolName)) {
    expandedTools.value.delete(toolName)
  } else {
    expandedTools.value.add(toolName)
  }
}

const fetchTools = async () => {
  try {
    isLoading.value = true
    const response = await fetch('http://localhost:8000/tools')
    if (!response.ok) {
      throw new Error('Failed to fetch tools')
    }
    tools.value = await response.json()
    // Select all tools by default
    selectedTools.value = new Set(tools.value.map(tool => tool.name))
  } catch (error) {
    console.error('Error fetching tools:', error)
  } finally {
    isLoading.value = false
  }
}

const filteredAndGroupedTools = computed(() => {
  const filtered = tools.value.filter(tool => {
    const searchLower = searchQuery.value.toLowerCase()
    return (
      tool.name.toLowerCase().includes(searchLower) ||
      tool.description.toLowerCase().includes(searchLower) ||
      (tool.group?.toLowerCase().includes(searchLower) ?? false)
    )
  })

  const grouped = filtered.reduce((acc, tool) => {
    const group = tool.group || 'Uncategorized'
    if (!acc[group]) {
      acc[group] = []
    }
    acc[group].push(tool)
    return acc
  }, {} as Record<string, Tool[]>)

  return grouped
})

onMounted(() => {
  fetchTools()
})
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-semibold text-gray-900 mb-6">Available Tools</h1>
    
    <div class="bg-white rounded-lg shadow">
      <div class="p-4 border-b">
        <div class="flex items-center justify-between mb-4">
          <span class="text-sm font-medium text-gray-700">{{ tools.length }} tools available</span>
          <span class="text-sm text-gray-500">{{ selectedTools.size }} selected</span>
        </div>
        
        <!-- Search Input -->
        <div class="relative">
          <div class="absolute inset-y-0 left-0 pl-3 flex items-center pointer-events-none">
            <MagnifyingGlassIcon class="h-5 w-5 text-gray-400" />
          </div>
          <input
            type="text"
            v-model="searchQuery"
            placeholder="Search tools by name, description, or category..."
            class="block w-full pl-10 pr-3 py-2 border border-gray-300 rounded-md leading-5 bg-white placeholder-gray-500 focus:outline-none focus:placeholder-gray-400 focus:ring-1 focus:ring-blue-500 focus:border-blue-500 sm:text-sm"
          />
        </div>
      </div>

      <div class="divide-y">
        <div v-if="isLoading" class="p-4 text-gray-500">
          Loading tools...
        </div>
        
        <template v-else>
          <div v-for="(groupTools, groupName) in filteredAndGroupedTools" :key="groupName" class="p-4">
            <h2 class="text-lg font-medium text-gray-900 mb-3">{{ groupName }}</h2>
            <div class="space-y-4">
              <div v-for="tool in groupTools" :key="tool.name" class="bg-gray-50 rounded-lg p-3">
                <div class="flex items-start space-x-3">
                  <input
                    type="checkbox"
                    :id="tool.name"
                    :value="tool.name"
                    v-model="selectedTools"
                    class="mt-1 rounded text-blue-600"
                  />
                  <div class="flex-1">
                    <div 
                      @click="toggleTool(tool.name)"
                      class="flex items-center space-x-2 cursor-pointer hover:bg-gray-100 p-2 rounded-lg transition-colors duration-150"
                    >
                      <component 
                        :is="expandedTools.has(tool.name) ? ChevronDownIcon : ChevronRightIcon"
                        class="h-4 w-4 text-gray-500"
                      />
                      <div>
                        <div class="font-medium text-gray-900">{{ tool.name }}</div>
                        <div class="text-sm text-gray-500">{{ tool.description }}</div>
                      </div>
                    </div>
                    
                    <!-- Expanded Content -->
                    <div v-if="expandedTools.has(tool.name)" class="mt-3 pl-6">
                      <div class="text-sm text-gray-700 mb-2">Input Schema:</div>
                      <pre class="text-xs bg-white p-3 rounded-lg overflow-x-auto border border-gray-200">{{ JSON.stringify(tool.inputSchema, null, 2) }}</pre>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
pre {
  white-space: pre-wrap;
  word-wrap: break-word;
}
</style> 