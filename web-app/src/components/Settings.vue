<script setup lang="ts">
import { useToolStore } from '@/stores/tools'
import Badge from '@/components/shared/Badge.vue'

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
    
    <!-- Settings sections -->
    <div class="space-y-8">
      
      <!-- ===== GENERAL SETTINGS ===== -->
      <section>
        <div class="mb-4">
          <h2 class="text-lg font-semibold text-gray-900">General</h2>
          <p class="text-sm text-gray-600 mt-1">Core application preferences and behavior</p>
        </div>
        
        <div class="space-y-3">
          <!-- Streaming Responses -->
          <div class="bg-white border border-gray-200 rounded-lg p-4 hover:border-gray-300 transition-colors">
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
      </section>

      <!-- ===== MASTER AGENT CAPABILITIES ===== -->
      <section>
        <div class="mb-4">
          <h2 class="text-lg font-semibold text-gray-900">Master Agent Capabilities</h2>
          <p class="text-sm text-gray-600 mt-1">Configure which AI capabilities the master agent should use</p>
          <p class="text-xs text-gray-500 mt-2 italic">Note: These settings override the agent's built-in defaults. When disabled, the capability will not be used.</p>
        </div>
        
        <!-- Knowledge & Information -->
        <div class="mb-6">
          <div class="flex items-center gap-2 mb-3">
            <h3 class="text-md font-medium text-gray-800">Knowledge & Information</h3>
            <Badge variant="green" size="small" text="1 setting" />
          </div>
          <div class="space-y-3">
            <div class="bg-white border border-gray-200 rounded-lg p-4 hover:border-gray-300 transition-colors">
              <div class="flex items-center justify-between">
                <div>
                  <h4 class="font-medium text-gray-900">Knowledge Retrieval</h4>
                  <p class="text-sm text-gray-600 mt-1">Search and retrieve information from knowledge bases</p>
                </div>
                <button
                  @click="toolStore.enableRetrieval = !toolStore.enableRetrieval"
                  type="button"
                  :class="[
                    toolStore.enableRetrieval ? 'bg-blue-600' : 'bg-gray-200',
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      toolStore.enableRetrieval ? 'translate-x-5' : 'translate-x-0',
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- Cognitive Capabilities -->
        <div class="mb-6">
          <div class="flex items-center gap-2 mb-3">
            <h3 class="text-md font-medium text-gray-800">Cognitive Capabilities</h3>
            <Badge variant="purple" size="small" text="3 settings" />
          </div>
          <div class="space-y-3">
            <!-- Task Planning -->
            <div class="bg-white border border-gray-200 rounded-lg p-4 hover:border-gray-300 transition-colors">
              <div class="flex items-center justify-between">
                <div>
                  <h4 class="font-medium text-gray-900">Task Planning</h4>
                  <p class="text-sm text-gray-600 mt-1">Break down complex requests into structured plans</p>
                </div>
                <button
                  @click="toolStore.enablePlanning = !toolStore.enablePlanning"
                  type="button"
                  :class="[
                    toolStore.enablePlanning ? 'bg-blue-600' : 'bg-gray-200',
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      toolStore.enablePlanning ? 'translate-x-5' : 'translate-x-0',
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>
            
            <!-- Step-by-Step Reasoning -->
            <div class="bg-white border border-gray-200 rounded-lg p-4 hover:border-gray-300 transition-colors">
              <div class="flex items-center justify-between">
                <div>
                  <h4 class="font-medium text-gray-900">Step-by-Step Reasoning</h4>
                  <p class="text-sm text-gray-600 mt-1">Analyze problems with detailed logical reasoning</p>
                </div>
                <button
                  @click="toolStore.enableReasoning = !toolStore.enableReasoning"
                  type="button"
                  :class="[
                    toolStore.enableReasoning ? 'bg-blue-600' : 'bg-gray-200',
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      toolStore.enableReasoning ? 'translate-x-5' : 'translate-x-0',
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>
            
            <!-- Response Reflection -->
            <div class="bg-white border border-gray-200 rounded-lg p-4 hover:border-gray-300 transition-colors">
              <div class="flex items-center justify-between">
                <div>
                  <h4 class="font-medium text-gray-900">Response Reflection</h4>
                  <p class="text-sm text-gray-600 mt-1">Review and improve responses before finalizing</p>
                </div>
                <button
                  @click="toolStore.enableReflection = !toolStore.enableReflection"
                  type="button"
                  :class="[
                    toolStore.enableReflection ? 'bg-blue-600' : 'bg-gray-200',
                    'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2'
                  ]"
                >
                  <span
                    :class="[
                      toolStore.enableReflection ? 'translate-x-5' : 'translate-x-0',
                      'pointer-events-none relative inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out'
                    ]"
                  />
                </button>
              </div>
            </div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template> 