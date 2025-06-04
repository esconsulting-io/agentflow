<script setup lang="ts">
import { useToolStore } from '@/stores/tools'
const toolStore = useToolStore()
</script>

<template>
  <!-- ChatGPT-inspired minimal settings page -->
  <div class="max-w-4xl mx-auto py-8 px-6">
    <!-- Simple header -->
    <div class="mb-8">
      <h1 class="text-2xl font-normal text-gray-900 mb-2">Settings</h1>
      <p class="text-gray-600">Manage your application preferences</p>
    </div>
    
    <!-- Settings list -->
    <div class="space-y-6">
      <div class="border border-gray-200 rounded-xl overflow-hidden">
        <div class="p-6">
          <div class="flex items-center justify-between">
            <div>
              <h3 class="font-medium text-gray-900">Streaming Responses</h3>
              <p class="text-sm text-gray-600 mt-1">Enable real-time streaming of AI responses</p>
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
      </div>
    </div>
  </div>
</template> 