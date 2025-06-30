<script setup lang="ts">
import { useToolStore } from '@/stores/tools'
const toolStore = useToolStore()

// Helper function to create a three-state toggle (null = default, true = enabled, false = disabled)
function toggleCapability(current: boolean | null): boolean | null {
  if (current === null) return true
  if (current === true) return false
  return null // false -> null
}

// Helper function to get display state for three-state toggle
function getToggleState(value: boolean | null) {
  if (value === null) return 'default'
  if (value === true) return 'enabled'
  return 'disabled'
}

// Helper function to get toggle classes
function getToggleClasses(value: boolean | null) {
  if (value === true) return 'bg-blue-600'
  if (value === false) return 'bg-red-500'
  return 'bg-gray-200'
}

// Helper function to get toggle position
function getTogglePosition(value: boolean | null) {
  if (value === true) return 'translate-x-5'
  if (value === false) return 'translate-x-0'
  return 'translate-x-2.5'
}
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
      <!-- Streaming Settings -->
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

      <!-- Agent Capabilities -->
      <div class="border border-gray-200 rounded-xl overflow-hidden">
        <div class="p-6">
          <div class="mb-4">
            <h3 class="font-medium text-gray-900">Agent Capabilities</h3>
            <p class="text-sm text-gray-600 mt-1">Override default capabilities per conversation. Gray = use defaults, Blue = force enabled, Red = force disabled</p>
          </div>
          
          <div class="space-y-4">
            <!-- Knowledge Retrieval -->
            <div class="flex items-center justify-between">
              <div>
                <h4 class="font-medium text-gray-900">Knowledge Retrieval</h4>
                <p class="text-sm text-gray-600">Search knowledge bases for context</p>
              </div>
              <div class="flex items-center space-x-2">
                <span class="text-xs text-gray-500">{{ getToggleState(toolStore.enableRetrieval) }}</span>
                <button
                  @click="toolStore.enableRetrieval = toggleCapability(toolStore.enableRetrieval)"
                  type="button"
                  :class="[
                    getToggleClasses(toolStore.enableRetrieval),
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      getTogglePosition(toolStore.enableRetrieval),
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>

            <!-- Planning -->
            <div class="flex items-center justify-between">
              <div>
                <h4 class="font-medium text-gray-900">Planning</h4>
                <p class="text-sm text-gray-600">Plan complex multi-step tasks</p>
              </div>
              <div class="flex items-center space-x-2">
                <span class="text-xs text-gray-500">{{ getToggleState(toolStore.enablePlanning) }}</span>
                <button
                  @click="toolStore.enablePlanning = toggleCapability(toolStore.enablePlanning)"
                  type="button"
                  :class="[
                    getToggleClasses(toolStore.enablePlanning),
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      getTogglePosition(toolStore.enablePlanning),
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>

            <!-- Reasoning -->
            <div class="flex items-center justify-between">
              <div>
                <h4 class="font-medium text-gray-900">Reasoning</h4>
                <p class="text-sm text-gray-600">Apply logical reasoning to responses</p>
              </div>
              <div class="flex items-center space-x-2">
                <span class="text-xs text-gray-500">{{ getToggleState(toolStore.enableReasoning) }}</span>
                <button
                  @click="toolStore.enableReasoning = toggleCapability(toolStore.enableReasoning)"
                  type="button"
                  :class="[
                    getToggleClasses(toolStore.enableReasoning),
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      getTogglePosition(toolStore.enableReasoning),
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>

            <!-- Reflection -->
            <div class="flex items-center justify-between">
              <div>
                <h4 class="font-medium text-gray-900">Reflection</h4>
                <p class="text-sm text-gray-600">Review and improve responses</p>
              </div>
              <div class="flex items-center space-x-2">
                <span class="text-xs text-gray-500">{{ getToggleState(toolStore.enableReflection) }}</span>
                <button
                  @click="toolStore.enableReflection = toggleCapability(toolStore.enableReflection)"
                  type="button"
                  :class="[
                    getToggleClasses(toolStore.enableReflection),
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      getTogglePosition(toolStore.enableReflection),
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template> 