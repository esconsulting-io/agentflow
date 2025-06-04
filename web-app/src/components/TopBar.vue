<script setup lang="ts">
import { ref } from 'vue'
import { ShareIcon, EllipsisHorizontalIcon, ChevronDownIcon } from '@heroicons/vue/24/outline'

const showModelDropdown = ref(false)
const selectedModel = ref('GPT-4o')

const modelOptions = [
  { id: 'gpt-4o', name: 'GPT-4o', description: 'Our most capable model' },
  { id: 'gpt-4o-mini', name: 'GPT-4o mini', description: 'Faster and more affordable' },
  { id: 'claude-3.5-sonnet', name: 'Claude 3.5 Sonnet', description: 'Anthropic\'s latest model' }
]

const selectModel = (model: typeof modelOptions[0]) => {
  selectedModel.value = model.name
  showModelDropdown.value = false
}
</script>

<template>
  <!-- ChatGPT-inspired minimal header -->
  <header class="flex items-center justify-between px-4 py-3 border-b border-gray-200">
    <!-- Left section - Model selector -->
    <div class="flex items-center">
      <!-- Model dropdown -->
      <div class="relative">
        <button 
          @click="showModelDropdown = !showModelDropdown"
          class="flex items-center space-x-2 px-3 py-1.5 bg-gray-100 hover:bg-gray-200 rounded-lg transition-colors"
        >
          <span class="text-sm font-medium text-gray-900">{{ selectedModel }}</span>
          <ChevronDownIcon class="h-4 w-4 text-gray-600" />
        </button>
        
        <!-- Model dropdown menu -->
        <div 
          v-if="showModelDropdown"
          class="absolute top-full mt-2 left-0 w-64 bg-white border border-gray-200 rounded-xl shadow-lg z-50"
        >
          <div class="p-2">
            <button
              v-for="model in modelOptions"
              :key="model.id"
              @click="selectModel(model)"
              class="w-full flex items-start px-3 py-2 text-left hover:bg-gray-100 rounded-lg transition-colors"
              :class="{ 'bg-gray-100': selectedModel === model.name }"
            >
              <div class="flex-1">
                <div class="text-sm font-medium text-gray-900">{{ model.name }}</div>
                <div class="text-xs text-gray-500 mt-0.5">{{ model.description }}</div>
              </div>
              <div v-if="selectedModel === model.name" class="w-2 h-2 bg-blue-600 rounded-full mt-2 ml-2"></div>
            </button>
          </div>
        </div>
      </div>
    </div>
    
    <!-- Center - App title -->
    <div class="flex-1 flex justify-center">
      <h1 class="text-lg font-medium text-gray-900">Customer Success Agent</h1>
    </div>

    <!-- Right section - minimal actions -->
    <div class="flex items-center space-x-2">
      <button class="p-2 text-gray-500 hover:text-gray-700 hover:bg-gray-100 rounded-lg transition-colors">
        <ShareIcon class="h-4 w-4" />
      </button>
      <button class="p-2 text-gray-500 hover:text-gray-700 hover:bg-gray-100 rounded-lg transition-colors">
        <EllipsisHorizontalIcon class="h-4 w-4" />
      </button>
    </div>
  </header>
  
  <!-- Overlay to close dropdown when clicking outside -->
  <div 
    v-if="showModelDropdown" 
    @click="showModelDropdown = false"
    class="fixed inset-0 z-40"
  ></div>
</template> 