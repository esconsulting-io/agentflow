<script setup lang="ts">
import { useToolStore } from '@/stores/tools'
const toolStore = useToolStore()
</script>

<template>
  <div class="p-4 space-y-6">
    <h2 class="text-xl font-semibold">Settings</h2>
    
    <!-- Streaming Toggle -->
    <div class="flex items-center justify-between">
      <div>
        <h3 class="text-sm font-medium text-gray-900">Streaming Responses</h3>
        <p class="text-sm text-gray-500">Enable real-time streaming of AI responses</p>
      </div>
      <button
        @click="toolStore.streamingEnabled = !toolStore.streamingEnabled"
        type="button"
        :class="[
          toolStore.streamingEnabled ? 'bg-blue-600' : 'bg-gray-200',
          'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
        ]"
      >
        <span
          :class="[
            toolStore.streamingEnabled ? 'translate-x-5' : 'translate-x-0',
            'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
          ]"
        />
      </button>
    </div>
  </div>
</template> 